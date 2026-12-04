"""Step 8: finalise + settle + platform meters, Stripe mocked (HANDOFF 12.2-12.4, 13.1, 17A).

Acceptance: re-running the finalise job after a simulated crash gives one adjustment line and
one finalisation; invoice.paid -> SETTLED -> exactly one meter event. Every scenario ends in an
invoice whose total Stripe reports equals the expected amount to the cent.
"""

import pytest
from fastapi.testclient import TestClient

import app.api as api
from app.billing import finalise as F
from app.main import app
from app.state_machine import shipment_machine
from evidence_kit import as_user, gen, record_scans
from fake_stripe import FakeStripe
from logger_sim.device import Logger
from test_ingest import count, pair, register, upload
from test_money_path import completed_event, paid_deposit, post_event, refs, state


@pytest.fixture
def fake(monkeypatch):
    f = FakeStripe()
    monkeypatch.setattr(api, "exporter_client", lambda conn, sid: f)
    monkeypatch.setattr(api, "platform_client", lambda: f)
    import dataclasses
    monkeypatch.setattr(F, "settings", dataclasses.replace(F.settings, demo_mode=True))
    return f


@pytest.fixture
def client(conn, fake):
    return as_user(TestClient(app), "usr_exporter")


@pytest.fixture
def lg(tmp_path):
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    return lg


def delivered(client, conn, fake, lg, scenario):
    """Real money path (fake Stripe) to DEPOSIT_PAID, then the signed log + scans, verified."""
    s = paid_deposit(client, conn, fake)
    assert post_event(client, completed_event(s["session_id"], eid="evt_dep")).status_code == 200
    assert state(conn) == "DEPOSIT_PAID"
    conn.execute("UPDATE exporters SET platform_customer_id = 'cus_platform_exp'")
    conn.commit()
    as_user(client, "usr_admin")
    assert register(client, lg).status_code == 201
    assert pair(client, lg).status_code == 201
    envs = gen(lg, scenario)
    upload(client, lg, envs)
    record_scans(conn, envs)
    return client.post("/shipments/shp_demo/verify").json()


def invoice(fake, conn):
    return fake.objects[refs(conn)["invoice_id"]]


def finalise_now(client):
    as_user(client, "usr_admin")
    return client.post("/shipments/shp_demo/finalise?end_window_now=true")


def paid_event(conn, eid="evt_paid", **obj):
    return {"id": eid, "type": "invoice.paid", "data": {"object": {
        "id": refs(conn)["invoice_id"], "metadata": {"shipment_id": "shp_demo"}, **obj}}}


# --- the four scenarios, each ending in a real (fake) Stripe invoice --------------------------

def test_case_a_adds_one_line_and_finalises_at_4960(client, conn, fake, lg):
    r = delivered(client, conn, fake, lg, "case_a")
    assert r["verdict"] == "pass" and state(conn) == "IN_REVIEW_WINDOW"
    assert refs(conn)["review_ends_at"] is not None        # window from terms review_window_s
    r = finalise_now(client)
    assert r.status_code == 200, r.text
    inv = invoice(fake, conn)
    assert (inv.status, inv.total) == ("open", 496_000)
    lines = [fake.objects[i] for i in inv.item_ids]
    kinds = sorted(x.metadata["kind"] for x in lines)
    assert kinds == ["deposit_credit", "temp_adjustment"]
    adj = next(x for x in lines if x.metadata["kind"] == "temp_adjustment")
    assert adj.amount == -64_000 and "tier 2" in adj.description and "95 min" in adj.description
    names = [c["name"] for c in inv.custom_fields]
    assert names[:3] == ["Terms hash", "Chain head", "Trust level"] and len(names) <= 4
    tok = conn.execute("SELECT evidence_token FROM shipments WHERE id = 'shp_demo'"
                       ).fetchone()["evidence_token"]
    assert f"/e/{tok}" in inv.footer and "/shipments/" not in inv.footer   # shared evidence link
    assert fake.calls_of("invoices.finalize") == 1 and fake.calls_of("invoices.send") == 1
    rf = refs(conn)
    assert state(conn) == "FINALISED" and rf["invoice_total_minor"] == 496_000
    assert rf["hosted_invoice_url"] and rf["adjustment_minor"] == 64_000
    assert count(conn, "audit_log", "action = 'review.window_ended_early'") == 1
    assert count(conn, "outbox", "kind = 'invoice'") == 2          # both parties
    as_user(client, "usr_importer")
    html = client.get("/shipments/shp_demo").text
    assert "$4,960.00" in html and "Pay invoice" in html and "Temperature adjustment" in html
    for who in (None, "usr_forwarder"):           # strangers never see the invoice card
        client.cookies.clear()
        if who:
            as_user(client, who)
        html = client.get("/shipments/shp_demo").text
        assert "invoice.stripe.com" not in html and 'id="invoice"' not in html


def test_clean_log_finalises_with_no_adjustment(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "clean")
    assert finalise_now(client).status_code == 200
    inv = invoice(fake, conn)
    assert inv.total == 560_000
    assert [fake.objects[i].metadata["kind"] for i in inv.item_ids] == ["deposit_credit"]
    assert state(conn) == "FINALISED"


def test_case_b_fca_keeps_5600_and_opens_claim(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_b")
    assert finalise_now(client).status_code == 200
    assert invoice(fake, conn).total == 560_000
    assert count(conn, "claims", "bearer = 'importer' AND against = 'airline'") == 1


def test_tampered_log_goes_to_manual_review_and_nothing_is_billed(client, conn, fake, lg):
    r = delivered(client, conn, fake, lg, "tampered")
    assert r["verdict"] != "pass" and state(conn) == "MANUAL_REVIEW"
    assert finalise_now(client).status_code == 409                    # no sign-offs yet
    inv = invoice(fake, conn)
    assert inv.status == "draft" and fake.calls_of("invoices.finalize") == 0
    assert count(conn, "adjustments") == 0


# --- crash safety -----------------------------------------------------------------------------

def test_retry_after_crash_before_db_write_gives_one_line_one_finalisation(
        client, conn, fake, lg, monkeypatch):
    delivered(client, conn, fake, lg, "case_a")
    real_fire = shipment_machine.fire
    boom = {"n": 1}

    def crash_once(c, sid, trigger, actor, ctx):
        if trigger == "review_window_end" and boom["n"]:
            boom["n"] = 0
            raise RuntimeError("worker killed after Stripe, before our commit")
        return real_fire(c, sid, trigger, actor, ctx)
    monkeypatch.setattr(shipment_machine, "fire", crash_once)
    with pytest.raises(RuntimeError):
        F.finalise(conn, fake, "shp_demo", "job:test", end_window_now=True)
    conn.rollback()
    assert state(conn) == "IN_REVIEW_WINDOW" and invoice(fake, conn).status == "open"
    F.finalise(conn, fake, "shp_demo", "job:test", end_window_now=True)
    conn.commit()
    F.finalise(conn, fake, "shp_demo", "job:test")                     # and once more
    inv = invoice(fake, conn)
    assert sum(fake.objects[i].metadata["kind"] == "temp_adjustment" for i in inv.item_ids) == 1
    assert fake.calls_of("invoices.finalize") == 1 and fake.calls_of("invoices.send") == 1
    assert inv.total == 496_000 and state(conn) == "FINALISED"
    assert count(conn, "audit_log", "action = 'stripe.invoice_finalized'") == 1


def test_send_failure_is_retried_without_refinalising(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    fake.fail_next = "send"
    assert finalise_now(client).status_code >= 500 or state(conn) == "IN_REVIEW_WINDOW"
    assert state(conn) == "IN_REVIEW_WINDOW"
    assert finalise_now(client).status_code == 200
    assert fake.calls_of("invoices.finalize") == 1 and state(conn) == "FINALISED"


def test_stripe_total_differs_from_ours_nothing_finalised(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    invoice(fake, conn).total -= 1                 # someone edited the draft in Stripe
    r = finalise_now(client)
    assert r.status_code == 409 and "differs" in r.json()["detail"]
    assert invoice(fake, conn).status == "draft" and state(conn) == "IN_REVIEW_WINDOW"
    assert count(conn, "audit_log", "action = 'stripe.invoice_total_mismatch'") == 1


def test_window_must_end_before_finalising(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_admin")
    r = client.post("/shipments/shp_demo/finalise")
    assert r.status_code == 409 and "open until" in r.json()["detail"]
    conn.execute("UPDATE stripe_refs SET review_ends_at = now() - interval '1 minute'")
    conn.commit()
    assert client.post("/admin/finalise-due").json()["results"] == [["shp_demo", "open"]]
    assert state(conn) == "FINALISED"


def test_only_admin_can_end_the_window(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    for who in ("usr_exporter", "usr_importer", "usr_forwarder"):
        as_user(client, who)
        assert client.post("/shipments/shp_demo/finalise?end_window_now=true").status_code == 403
    client.cookies.clear()
    assert client.post("/shipments/shp_demo/finalise?end_window_now=true").status_code == 401


# --- formal query and sign-off ------------------------------------------------------------------

def basis_seen(client):
    return client.get("/api/shipments/shp_demo/invoice").json()


def test_formal_query_pauses_then_both_sign_off_finalises(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/query", json={"reason": "Fish arrived soft on pallet 3"})
    assert r.status_code == 200 and state(conn) == "MANUAL_REVIEW"
    assert finalise_now(client).status_code == 409                     # paused
    b = basis_seen(client)
    assert b["total_minor"] == 496_000
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/signoff",
                    json={"basis_hash": b["hash"], "amount_minor": b["total_minor"]})
    assert r.status_code == 200 and r.json()["both_signed"] is False
    assert client.post("/shipments/shp_demo/signoff",
                       json={"basis_hash": b["hash"], "amount_minor": 496_000}).status_code == 409
    as_user(client, "usr_exporter")
    r = client.post("/shipments/shp_demo/signoff",
                    json={"basis_hash": b["hash"], "amount_minor": 496_000})
    assert r.status_code == 200 and r.json()["invoice"]["total_minor"] == 496_000
    assert state(conn) == "FINALISED" and count(conn, "review_signoffs") == 2


def test_signoff_on_a_different_amount_is_refused(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "tampered")
    b = basis_seen(client)
    assert b["total_minor"] == 560_000 and b["discount_minor"] == 0     # invoice untouched
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/signoff",
                    json={"basis_hash": b["hash"], "amount_minor": 500_000})
    assert r.status_code == 409 and count(conn, "review_signoffs") == 0


def test_tampered_after_both_sign_off_bills_the_agreed_amount(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "tampered")
    b = basis_seen(client)
    for who in ("usr_exporter", "usr_importer"):
        as_user(client, who)
        assert client.post("/shipments/shp_demo/signoff", json={
            "basis_hash": b["hash"], "amount_minor": b["total_minor"]}).status_code == 200
    inv = invoice(fake, conn)
    assert inv.status == "open" and inv.total == 560_000 and state(conn) == "FINALISED"
    assert "did not verify" in inv.footer


def test_strangers_cannot_query_or_sign(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    for who in ("usr_forwarder", "usr_admin"):
        as_user(client, who)
        assert client.post("/shipments/shp_demo/query",
                           json={"reason": "not my shipment"}).status_code == 403
    assert state(conn) == "IN_REVIEW_WINDOW"


def test_query_after_window_end_is_refused(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    conn.execute("UPDATE stripe_refs SET review_ends_at = now() - interval '1 second'")
    conn.commit()
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/query", json={"reason": "too late to complain"})
    assert r.status_code == 409 and state(conn) == "IN_REVIEW_WINDOW"


# --- invoice.paid -> SETTLED -> one meter event ---------------------------------------------------

def test_paid_settles_once_and_bills_us_once(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    finalise_now(client)
    fake.pay_invoice(refs(conn)["invoice_id"])
    assert post_event(client, paid_event(conn)).json()["outcome"] == "processed:settled"
    assert post_event(client, paid_event(conn)).json()["outcome"] == "duplicate"
    assert post_event(client, paid_event(conn, eid="evt_paid_2")).json()["outcome"] == \
        "duplicate:already_paid"
    assert state(conn) == "SETTLED" and refs(conn)["amount_paid_minor"] == 496_000
    assert list(fake.meter_events) == ["shipments_settled:shp_demo"]
    ev = fake.meter_events["shipments_settled:shp_demo"]
    assert ev.event_name == "shipments_settled" and \
        ev.payload == {"stripe_customer_id": "cus_platform_exp", "value": "1"}
    m = conn.execute("SELECT * FROM meter_events").fetchone()
    assert m["sent_at"] is not None and count(conn, "meter_events") == 1


def test_paid_event_body_is_not_trusted(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    finalise_now(client)                                   # open, not paid in Stripe
    r = post_event(client, paid_event(conn, status="paid", amount_paid=496_000))
    assert r.json()["outcome"] == "ignored:status_open" and state(conn) == "FINALISED"


def test_deposit_receipt_invoice_paid_is_not_the_balance(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    other = fake._create("in", {"metadata": {"shipment_id": "shp_demo"}}, {}, status="paid",
                         total=240_000, amount_paid=240_000)
    ev = {"id": "evt_rcpt", "type": "invoice.paid",
          "data": {"object": {"id": other.id, "metadata": {"shipment_id": "shp_demo"}}}}
    assert post_event(client, ev).json()["outcome"] == "ignored:not_the_balance_invoice"
    assert state(conn) == "IN_REVIEW_WINDOW"


def test_meter_failure_is_kept_and_retried_once(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    finalise_now(client)
    fake.pay_invoice(refs(conn)["invoice_id"])
    fake.fail_next = "meter"
    assert post_event(client, paid_event(conn)).json()["outcome"] == "processed:settled"
    m = conn.execute("SELECT * FROM meter_events").fetchone()
    assert m["sent_at"] is None and "unavailable" in m["last_error"]
    assert state(conn) == "SETTLED"                       # our billing never blocks theirs
    as_user(client, "usr_admin")
    assert client.post("/admin/meters/send").json()["results"] == [
        ["shipments_settled:shp_demo", "sent"]]
    assert client.post("/admin/meters/send").json()["results"] == []
    assert len(fake.meter_events) == 1


def test_paid_before_finalise_commit_still_settles(client, conn, fake, lg, monkeypatch):
    delivered(client, conn, fake, lg, "case_a")
    real_send = fake.v1.invoices.send_invoice

    def send_and_pay(iid, params=None, options=None):
        inv = real_send(iid, params, options)
        fake.pay_invoice(iid)                       # importer pays within milliseconds
        return inv
    monkeypatch.setattr(fake.v1.invoices, "send_invoice", send_and_pay)
    F.finalise(conn, fake, "shp_demo", "job:test", end_window_now=True)
    conn.commit()
    assert state(conn) == "SETTLED" and count(conn, "meter_events") == 1


def test_decision_tables_are_append_only(client, conn, owner_conn, fake, lg):
    import psycopg
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    client.post("/shipments/shp_demo/query", json={"reason": "Fish arrived soft on pallet 3"})
    with pytest.raises(psycopg.errors.Error):
        conn.execute("UPDATE review_queries SET reason = 'nothing to see'")
    conn.rollback()


def test_window_cannot_be_cut_short_outside_demo(client, conn, fake, lg, monkeypatch):
    delivered(client, conn, fake, lg, "case_a")
    import dataclasses
    monkeypatch.setattr(F, "settings", dataclasses.replace(F.settings, demo_mode=False))
    r = finalise_now(client)
    assert r.status_code == 403 and "demo-only" in r.json()["detail"]
    assert state(conn) == "IN_REVIEW_WINDOW" and fake.calls_of("invoices.finalize") == 0


def test_query_text_is_shown_only_to_the_parties(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    client.post("/shipments/shp_demo/query", json={"reason": "Confidential dispute text"})
    assert "Confidential dispute text" in client.get("/shipments/shp_demo").text
    as_user(client, "usr_forwarder")
    assert "Confidential dispute text" not in client.get("/shipments/shp_demo").text


def test_query_after_finalisation_claimed_is_refused(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    conn.execute("UPDATE stripe_refs SET finalising_at = now()")   # finalise job holds the claim
    conn.commit()
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/query", json={"reason": "Racing the finaliser"})
    assert r.status_code == 409 and state(conn) == "IN_REVIEW_WINDOW"


def test_finalise_stops_if_a_query_moved_the_shipment_first(client, conn, fake, lg, monkeypatch):
    delivered(client, conn, fake, lg, "case_a")
    real_basis = F.basis

    def query_lands_meanwhile(c, sid):
        b = real_basis(c, sid)
        if state(conn) == "IN_REVIEW_WINDOW":
            F.raise_query(conn, sid, "usr_importer", "Arrived soft, querying now")
            conn.commit()
        return b
    monkeypatch.setattr(F, "basis", query_lands_meanwhile)
    with pytest.raises(F.MoneyPathError) as e:
        F.finalise(conn, fake, "shp_demo", "job:test", end_window_now=True)
    assert e.value.status == 409 and state(conn) == "MANUAL_REVIEW"
    assert invoice(fake, conn).status == "draft" and fake.calls_of("invoices.finalize") == 0


def test_sweep_continues_past_a_stripe_error(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    conn.execute("UPDATE stripe_refs SET review_ends_at = now() - interval '1 minute'")
    conn.commit()
    fake.fail_next = "finalize"
    res = F.finalise_due(conn, lambda sid: fake)
    assert res == [("shp_demo", "error:APIConnectionError")]
    assert F.finalise_due(conn, lambda sid: fake) == [("shp_demo", "open")]


def test_zero_balance_invoice_records_the_payment(client, conn, fake, lg, monkeypatch):
    delivered(client, conn, fake, lg, "case_a")
    real = fake.v1.invoices.finalize_invoice

    def finalize_as_paid(iid, params=None, options=None):
        inv = real(iid, params, options)
        inv.status, inv.amount_paid = "paid", inv.total       # Stripe: $0 due -> paid at once
        return inv
    monkeypatch.setattr(fake.v1.invoices, "finalize_invoice", finalize_as_paid)
    F.finalise(conn, fake, "shp_demo", "job:test", end_window_now=True)
    conn.commit()
    rf = refs(conn)
    assert state(conn) == "SETTLED" and rf["paid_at"] is not None
    assert rf["amount_paid_minor"] == 496_000


# --- seller's adjustment: before the invoice is issued only ----------------------------------------

def reduce(client, amount, reason="Two cartons arrived soft"):
    as_user(client, "usr_exporter")
    return client.post("/shipments/shp_demo/seller-adjustments",
                       json={"amount_minor": amount, "reason": reason})


def test_exporter_reduces_price_in_review_window_and_it_lands_on_the_invoice(
        client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    r = reduce(client, 10_000)
    assert r.status_code == 200 and r.json()["total_minor"] == 486_000
    assert finalise_now(client).status_code == 200
    inv = invoice(fake, conn)
    lines = {fake.objects[i].metadata["kind"]: fake.objects[i] for i in inv.item_ids}
    assert lines["seller_adjustment"].amount == -10_000
    assert "Two cartons arrived soft" in lines["seller_adjustment"].description
    assert inv.total == 486_000 and state(conn) == "FINALISED"
    F.finalise(conn, fake, "shp_demo", "job:test")           # re-run: no second line
    assert sum(fake.objects[i].metadata["kind"] == "seller_adjustment" for i in inv.item_ids) == 1


def test_no_reduction_once_the_invoice_is_issued(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    finalise_now(client)
    r = reduce(client, 10_000)
    assert r.status_code == 409 and "before the invoice is issued" in r.json()["detail"]
    as_user(client, "usr_exporter")
    assert client.post("/shipments/shp_demo/credit-notes", json={}).status_code in (404, 405)
    assert 'seller-adjustment' not in client.get("/shipments/shp_demo").text
    assert count(conn, "seller_adjustments") == 0


def test_only_the_exporter_reduces_and_never_below_zero(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    for who in ("usr_importer", "usr_forwarder", "usr_admin"):
        as_user(client, who)
        assert client.post("/shipments/shp_demo/seller-adjustments", json={
            "amount_minor": 100, "reason": "not my call"}).status_code == 403
    assert reduce(client, 496_001).status_code == 409
    conn.execute("UPDATE stripe_refs SET finalising_at = now()")
    conn.commit()
    assert reduce(client, 100).status_code == 409                 # invoice being issued


def test_query_then_reduction_needs_fresh_signoffs(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    client.post("/shipments/shp_demo/query", json={"reason": "Fish arrived soft on pallet 3"})
    old = basis_seen(client)
    as_user(client, "usr_importer")
    assert client.post("/shipments/shp_demo/signoff", json={
        "basis_hash": old["hash"], "amount_minor": old["total_minor"]}).status_code == 200
    assert reduce(client, 20_000, "Pallet 3 written off, agreed").status_code == 200
    new = basis_seen(client)
    assert new["total_minor"] == 476_000 and new["hash"] != old["hash"]
    as_user(client, "usr_exporter")                    # signing the OLD amount no longer works
    assert client.post("/shipments/shp_demo/signoff", json={
        "basis_hash": old["hash"], "amount_minor": old["total_minor"]}).status_code == 409
    for who in ("usr_exporter", "usr_importer"):
        as_user(client, who)
        r = client.post("/shipments/shp_demo/signoff", json={
            "basis_hash": new["hash"], "amount_minor": 476_000})
        assert r.status_code == 200, r.text
    assert invoice(fake, conn).total == 476_000 and state(conn) == "FINALISED"

