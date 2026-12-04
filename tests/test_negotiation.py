"""Step 9b: negotiated settlement in manual review (offers, counter-offers, messages).

Trust rules under test: nothing is billed until both parties agree to one exact amount; an
offer is never above the current balance nor below $0; only the OTHER party accepts; any change
to the invoice makes open offers outdated; everything is append-only and in the ledger; the
evidence findings stay on record whatever is agreed; nothing changes once the invoice is issued.
"""

import psycopg
import pytest

from app.billing import negotiation as N
from evidence_kit import as_user
from test_finalise import (basis_seen, client, delivered, fake, finalise_now,  # noqa: F401
                           invoice, lg, reduce)
from test_ingest import count
from test_money_path import state


def offer(client, who, balance, reason="Handover time does not match the airline", **kw):
    as_user(client, who)
    return client.post("/shipments/shp_demo/offers",
                       json={"balance_minor": balance, "reason": reason, **kw})


def open_id(client, who="usr_admin"):
    as_user(client, who)
    o = client.get("/api/shipments/shp_demo/settlement").json()["open"]
    return o and o["id"]


def accept(client, who, oid, balance):
    as_user(client, "usr_admin")
    b = basis_seen(client)
    as_user(client, who)
    return client.post(f"/shipments/shp_demo/offers/{oid}/accept",
                       json={"balance_minor": balance, "basis_hash": b["hash"]})


def tampered(client, conn, fake, lg):
    r = delivered(client, conn, fake, lg, "tampered")
    assert state(conn) == "MANUAL_REVIEW"
    return r


# --- the demo flow --------------------------------------------------------------------------

def test_importer_offers_exporter_counters_importer_accepts_and_invoice_is_issued(
        client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    assert offer(client, "usr_importer", 400_000, airline_claim=True).status_code == 200
    first = open_id(client)
    assert offer(client, "usr_exporter", 500_000, "Meet halfway: log tampered on our side"
                 ).status_code == 200
    second = open_id(client)
    assert second != first
    assert finalise_now(client).status_code == 409                # still no agreement
    r = accept(client, "usr_importer", second, 500_000)
    assert r.status_code == 200, r.text
    assert r.json()["invoice"]["total_minor"] == 500_000
    inv = invoice(fake, conn)
    assert inv.status == "open" and inv.total == 500_000 and state(conn) == "FINALISED"
    lines = [fake.objects[i] for i in inv.item_ids]
    agreed = [x for x in lines if x.metadata["kind"] == "seller_adjustment"]
    assert len(agreed) == 1 and agreed[0].amount == -60_000
    assert agreed[0].description.startswith("Agreed settlement: Meet halfway")
    assert "agreed by both parties" in inv.footer and "did not verify" in inv.footer
    outcomes = {r["offer_id"]: r["outcome"] for r in conn.execute(
        "SELECT offer_id, outcome FROM settlement_offer_outcomes")}
    assert outcomes == {first: "countered", second: "accepted"}
    signed = conn.execute("SELECT party, amount_seen_minor FROM review_signoffs").fetchall()
    assert sorted((s["party"], s["amount_seen_minor"]) for s in signed) == [
        ("exporter", 500_000), ("importer", 500_000)]
    actions = [r["action"] for r in conn.execute(
        "SELECT action FROM audit_log WHERE action LIKE 'settlement.%' ORDER BY seq")]
    assert actions == ["settlement.offer", "settlement.offer", "settlement.offer_accepted"]
    assert N.view(conn, "shp_demo")["airline_claim"] is True


def test_query_with_a_proposal_opens_the_first_offer(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/query", json={
        "reason": "Pallet 3 soft on arrival", "proposed_balance_minor": 450_000,
        "airline_claim": True})
    assert r.status_code == 200 and state(conn) == "MANUAL_REVIEW"
    o = conn.execute("SELECT * FROM settlement_offers").fetchone()
    assert o["party"] == "importer" and o["balance_minor"] == 450_000
    assert o["base_total_minor"] == 496_000 and o["query_id"] == r.json()["query_id"]
    assert accept(client, "usr_exporter", o["id"], 450_000).status_code == 200
    assert invoice(fake, conn).total == 450_000


def test_accepting_the_full_amount_adds_no_line(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_exporter", 560_000, "Evidence aside, the goods were fine")
    assert accept(client, "usr_importer", open_id(client), 560_000).status_code == 200
    inv = invoice(fake, conn)
    assert inv.total == 560_000 and count(conn, "seller_adjustments") == 0


def test_zero_balance_can_be_agreed(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 0, "Whole consignment rejected at the cold store")
    assert accept(client, "usr_exporter", open_id(client), 0).status_code == 200
    assert invoice(fake, conn).total == 0


# --- bounds and who may do what ----------------------------------------------------------------

@pytest.mark.parametrize("balance, status", [(560_001, 409), (-1, 422)])
def test_offer_never_above_the_balance_or_below_zero(client, conn, fake, lg, balance, status):
    tampered(client, conn, fake, lg)
    assert offer(client, "usr_importer", balance).status_code == status
    assert count(conn, "settlement_offers") == 0


def test_you_cannot_accept_your_own_offer(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    r = accept(client, "usr_importer", open_id(client), 400_000)
    assert r.status_code == 409 and state(conn) == "MANUAL_REVIEW"


def test_strangers_and_admin_cannot_offer_accept_or_message(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    for who in ("usr_forwarder", "usr_admin"):
        assert offer(client, who, 400_000).status_code == 403
        assert accept(client, who, oid, 400_000).status_code == 403
        as_user(client, who)
        assert client.post("/shipments/shp_demo/messages",
                           json={"body": "hello"}).status_code == 403
    as_user(client, "usr_forwarder")
    assert client.get("/api/shipments/shp_demo/settlement").status_code == 404
    assert state(conn) == "MANUAL_REVIEW"


def test_accepting_an_amount_other_than_the_offer_is_refused(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    assert accept(client, "usr_exporter", open_id(client), 300_000).status_code == 409
    assert count(conn, "review_signoffs") == 0


def test_a_countered_offer_cannot_be_accepted(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    first = open_id(client)
    offer(client, "usr_exporter", 520_000, "Counter: most cartons fine")
    r = accept(client, "usr_exporter", first, 400_000)
    assert r.status_code == 409 and "no longer open" in r.json()["detail"]


def test_withdraw_only_by_the_proposer(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    as_user(client, "usr_exporter")
    assert client.post(f"/shipments/shp_demo/offers/{oid}/withdraw").status_code == 403
    as_user(client, "usr_importer")
    assert client.post(f"/shipments/shp_demo/offers/{oid}/withdraw").status_code == 200
    assert open_id(client) is None


def test_offers_only_in_manual_review_and_never_after_issue(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")                  # IN_REVIEW_WINDOW
    r = offer(client, "usr_importer", 400_000)
    assert r.status_code == 409 and "formal query first" in r.json()["detail"]
    finalise_now(client)
    assert offer(client, "usr_importer", 400_000).status_code == 409
    as_user(client, "usr_importer")
    assert client.post("/shipments/shp_demo/messages", json={"body": "late"}).status_code == 409


def test_nothing_accepted_while_the_invoice_is_being_issued(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    conn.execute("UPDATE stripe_refs SET finalising_at = now()")
    conn.commit()
    assert accept(client, "usr_exporter", oid, 400_000).status_code == 409
    assert offer(client, "usr_exporter", 450_000).status_code == 409
    assert count(conn, "review_signoffs") == 0


# --- changes to the invoice make offers outdated --------------------------------------------------

def test_a_change_to_the_invoice_outdates_open_offers(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    client.post("/shipments/shp_demo/query", json={
        "reason": "Pallet 3 soft on arrival", "proposed_balance_minor": 450_000})
    oid = open_id(client)
    # A direct seller's adjustment (API) changes the basis: the offer no longer applies.
    assert reduce(client, 10_000).status_code == 200
    assert open_id(client) is None
    r = accept(client, "usr_exporter", oid, 450_000)
    assert r.status_code == 409 and count(conn, "review_signoffs") == 0


def test_stale_offer_on_a_changed_basis_is_marked_outdated(client, conn, fake, lg, owner_conn):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    # Simulate a basis change that bypassed close_open (e.g. a future code path).
    owner_conn.execute("INSERT INTO seller_adjustments (id, shipment_id, amount_minor, reason,"
                       " created_by) VALUES ('sla_x', 'shp_demo', 100, 'other change',"
                       " 'usr_exporter')")
    owner_conn.commit()
    r = accept(client, "usr_exporter", oid, 400_000)
    assert r.status_code == 409 and "no longer applies" in r.json()["detail"]
    assert conn.execute("SELECT outcome FROM settlement_offer_outcomes WHERE offer_id = %s",
                        (oid,)).fetchone()["outcome"] == "outdated"


def test_signoff_still_works_alongside_an_open_offer(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    b = basis_seen(client)
    for who in ("usr_exporter", "usr_importer"):
        as_user(client, who)
        assert client.post("/shipments/shp_demo/signoff", json={
            "basis_hash": b["hash"], "amount_minor": 560_000}).status_code == 200
    assert invoice(fake, conn).total == 560_000 and state(conn) == "FINALISED"


def test_issue_retry_after_stripe_failure(client, conn, fake, lg, monkeypatch):
    import stripe
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    real = fake.v1.invoices.finalize_invoice

    def boom(*a, **k):
        raise stripe.APIConnectionError("network down")
    monkeypatch.setattr(fake.v1.invoices, "finalize_invoice", boom)
    assert accept(client, "usr_exporter", oid, 400_000).status_code == 502
    assert state(conn) == "MANUAL_REVIEW" and count(conn, "review_signoffs") == 2
    assert offer(client, "usr_importer", 300_000).status_code == 409      # amount now locked
    monkeypatch.setattr(fake.v1.invoices, "finalize_invoice", real)
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/issue")
    assert r.status_code == 200, r.text
    assert invoice(fake, conn).total == 400_000 and state(conn) == "FINALISED"


# --- messages and the record -------------------------------------------------------------------

def test_messages_are_kept_and_never_change_money(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    before = basis_seen(client)["hash"]
    as_user(client, "usr_importer")
    assert client.post("/shipments/shp_demo/messages",
                       json={"body": "The handover photo looks reused."}).status_code == 200
    as_user(client, "usr_exporter")
    assert client.post("/shipments/shp_demo/messages",
                       json={"body": "Checking with our driver."}).status_code == 200
    assert basis_seen(client)["hash"] == before
    as_user(client, "usr_importer")
    msgs = client.get("/api/shipments/shp_demo/settlement").json()["messages"]
    assert [m["party"] for m in msgs] == ["importer", "exporter"]
    audit = conn.execute("SELECT payload_json FROM audit_log WHERE action ="
                         " 'settlement.message'").fetchall()
    assert len(audit) == 2 and "body" not in audit[0]["payload_json"]     # hash only


def test_settlement_tables_are_append_only(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    as_user(client, "usr_importer")
    client.post("/shipments/shp_demo/messages", json={"body": "hi"})
    for sql in ("UPDATE settlement_offers SET balance_minor = 1",
                "DELETE FROM settlement_messages",
                "UPDATE settlement_offer_outcomes SET outcome = 'accepted'"):
        with pytest.raises(psycopg.errors.Error):
            conn.execute(sql)
        conn.rollback()


def test_offer_outcome_can_only_be_written_once(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    conn.execute("INSERT INTO settlement_offer_outcomes (offer_id, shipment_id, outcome)"
                 " VALUES (%s, 'shp_demo', 'withdrawn')", (oid,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO settlement_offer_outcomes (offer_id, shipment_id, outcome)"
                     " VALUES (%s, 'shp_demo', 'accepted')", (oid,))
    conn.rollback()


# --- the page ---------------------------------------------------------------------------------

def test_review_page_shows_findings_offer_and_actions(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000, "Log tampered; pay for the good cartons only",
          airline_claim=True)
    as_user(client, "usr_exporter")
    html = client.get("/shipments/shp_demo").text
    assert "Why this needs both parties" in html and "Possible airline claim" in html
    assert "Accept $4,000.00 and issue the invoice" in html
    assert "Make a counter-offer" in html and "Log tampered; pay for the good cartons" in html
    as_user(client, "usr_importer")
    html = client.get("/shipments/shp_demo").text
    assert "Waiting for the exporter" in html and "Withdraw offer" in html
    assert "Accept $4,000.00" not in html


def test_ui_flow_offer_counter_accept(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    as_user(client, "usr_importer")
    r = client.post("/ui/shipments/shp_demo/offer", data={
        "balance": "4,000", "reason": "Handover forged", "airline_claim": "true"},
        follow_redirects=False)
    assert r.status_code == 303 and "err=" not in r.headers["location"]
    as_user(client, "usr_exporter")
    client.post("/ui/shipments/shp_demo/offer", data={"balance": "4800.50",
                                                      "reason": "Counter offer"})
    o = conn.execute("SELECT o.* FROM settlement_offers o ORDER BY created_at DESC"
                     " LIMIT 1").fetchone()
    assert o["balance_minor"] == 480_050
    b = basis_seen(client)
    as_user(client, "usr_importer")
    r = client.post(f"/ui/shipments/shp_demo/offer/{o['id']}/accept", data={
        "balance_minor": 480_050, "basis_hash": b["hash"]}, follow_redirects=False)
    assert "ok=" in r.headers["location"], r.headers["location"]
    assert invoice(fake, conn).total == 480_050 and state(conn) == "FINALISED"
    html = client.get("/shipments/shp_demo").text
    assert "Agreed balance due" in html and "Computed balance" in html


def test_ui_rejects_bad_amounts(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    as_user(client, "usr_importer")
    for bad in ("-5", "abc", "1.234", "1e9"):
        r = client.post("/ui/shipments/shp_demo/offer", data={"balance": bad, "reason": "reason"},
                        follow_redirects=False)
        assert "err=" in r.headers["location"]
    assert count(conn, "settlement_offers") == 0


def test_open_offer_amount_is_not_shown_to_outsiders(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 412_300)
    as_user(client, "usr_forwarder")
    assert "4,123.00" not in client.get("/shipments/shp_demo").text
    as_user(client, "usr_exporter")
    assert "4,123.00" in client.get("/shipments/shp_demo").text


def test_withdraw_refused_after_the_invoice_is_issued(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    b = basis_seen(client)
    for who in ("usr_exporter", "usr_importer"):
        as_user(client, who)
        client.post("/shipments/shp_demo/signoff",
                    json={"basis_hash": b["hash"], "amount_minor": 560_000})
    assert state(conn) == "FINALISED"
    as_user(client, "usr_importer")
    assert client.post(f"/shipments/shp_demo/offers/{oid}/withdraw").status_code == 409


def test_double_click_on_accept_is_not_an_error(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    assert accept(client, "usr_exporter", oid, 400_000).status_code == 200
    r = accept(client, "usr_exporter", oid, 400_000)
    assert r.status_code == 200 and r.json()["invoice"]["status"] == "already_finalised"
    assert count(conn, "seller_adjustments") == 1 and count(conn, "review_signoffs") == 2
    assert accept(client, "usr_importer", oid, 400_000).status_code == 409   # proposer: no


def test_issue_by_plain_signoff_closes_open_offers(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    b = basis_seen(client)
    for who in ("usr_exporter", "usr_importer"):
        as_user(client, who)
        client.post("/shipments/shp_demo/signoff",
                    json={"basis_hash": b["hash"], "amount_minor": 560_000})
    assert state(conn) == "FINALISED" and open_id(client) is None


def test_query_with_a_bad_proposal_explains_and_changes_nothing(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/query", json={
        "reason": "Pallet 3 soft on arrival", "proposed_balance_minor": 999_999})
    assert r.status_code == 409 and "between $0 and the current $4,960.00" in r.json()["detail"]
    assert state(conn) == "IN_REVIEW_WINDOW" and count(conn, "review_queries") == 0


def test_ui_double_click_on_accept_lands_on_success(client, conn, fake, lg):
    tampered(client, conn, fake, lg)
    offer(client, "usr_importer", 400_000)
    oid = open_id(client)
    b = basis_seen(client)
    as_user(client, "usr_exporter")
    for _ in range(2):
        r = client.post(f"/ui/shipments/shp_demo/offer/{oid}/accept", data={
            "balance_minor": 400_000, "basis_hash": b["hash"]}, follow_redirects=False)
        assert "ok=" in r.headers["location"], r.headers["location"]
