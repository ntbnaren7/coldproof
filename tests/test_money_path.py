"""Step 6: money path with Stripe mocked (HANDOFF 12, 17A step 6).

typed terms -> hash -> quote -> accept -> draft invoice -> deposit -> webhook (verify, dedupe,
re-fetch) -> DEPOSIT_PAID. Idempotency: retries never create a second Stripe object or line.
"""

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

import app.api as api
from app.billing import stripe_client
from app.main import app
from app.rules import terms as T
from evidence_kit import as_user
from fake_stripe import FakeStripe
from test_ingest import count

SECRET = "whsec_test_" + "x" * 24


@pytest.fixture
def fake(monkeypatch):
    f = FakeStripe()
    monkeypatch.setattr(api, "exporter_client", lambda conn, sid: f)
    return f


@pytest.fixture
def client(conn, fake):
    return as_user(TestClient(app), "usr_exporter")


def state(conn, sid="shp_demo"):
    return conn.execute("SELECT state FROM shipments WHERE id = %s", (sid,)).fetchone()["state"]


def refs(conn):
    return conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = 'shp_demo'").fetchone()


def terms_hash(conn):
    return conn.execute("SELECT t.canonical_hash FROM terms t JOIN shipments s ON s.terms_id = t.id"
                        " WHERE s.id = 'shp_demo'").fetchone()["canonical_hash"]


def to_quoted(client):
    as_user(client, "usr_exporter")
    assert client.post("/shipments/shp_demo/terms", json=T.worked_example()).status_code == 200
    r = client.post("/shipments/shp_demo/quote")
    assert r.status_code == 200, r.text
    return r


def to_accepted(client, conn):
    to_quoted(client)
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/accept", json={"terms_hash": terms_hash(conn)})
    assert r.status_code == 200, r.text
    return r


def signed(event: dict, secret=SECRET, ts=None):
    body = json.dumps(event).encode()
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"Stripe-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"}


def completed_event(session_id, eid="evt_1", shipment_id="shp_demo", **obj):
    return {"id": eid, "type": "checkout.session.completed",
            "data": {"object": {"id": session_id, "metadata": {"shipment_id": shipment_id},
                                **obj}}}


def post_event(client, event, **kw):
    body, headers = signed(event, **kw)
    return client.post("/webhooks/stripe/exporter", content=body, headers=headers)


def paid_deposit(client, conn, fake, pi="pi_A"):
    to_accepted(client, conn)
    s = client.post("/shipments/shp_demo/deposit").json()
    fake.pay_session(s["session_id"], pi)
    return s


# --- terms -----------------------------------------------------------------------------------

def test_typed_terms_are_hashed_and_approved(client, conn):
    r = client.post("/shipments/shp_demo/terms", json=T.worked_example()).json()
    from app.canonical import canonical_hash
    assert r["canonical_hash"] == canonical_hash(T.worked_example())
    assert state(conn) == "TERMS_APPROVED"
    t = conn.execute("SELECT * FROM terms").fetchone()
    assert t["approved_by"] == "usr_exporter" and t["body_canonical"].encode() == \
        __import__("app.canonical", fromlist=["canonical"]).canonical(T.worked_example())
    assert client.post("/shipments/shp_demo/terms", json=T.worked_example()).status_code == 409


@pytest.mark.parametrize("over, status", [
    ({"goods_value_minor": 799_999}, 422),          # must match the shipment
    ({"currency": "eur"}, 422),
    ({"cap_bp": 100}, 422),                         # invalid terms
])
def test_bad_terms_refused(client, conn, over, status):
    assert client.post("/shipments/shp_demo/terms",
                       json=T.worked_example(**over)).status_code == status
    assert state(conn) == "DRAFT"


def test_export_details_required_before_any_stripe_call(client, conn, fake):
    conn.execute("UPDATE importers SET address_line1 = NULL")
    conn.commit()
    r = client.post("/shipments/shp_demo/terms", json=T.worked_example())
    assert r.status_code == 409 and "address_line1" in r.json()["detail"]
    conn.execute("UPDATE importers SET address_line1 = 'x', country = 'IN'")
    conn.commit()
    r = client.post("/shipments/shp_demo/terms", json=T.worked_example())
    assert r.status_code == 409 and "outside" in r.json()["detail"]
    assert fake.calls == []


# --- quote -----------------------------------------------------------------------------------

def test_quote_carries_terms_hash_and_export_details(client, conn, fake):
    r = to_quoted(client).json()
    q = fake.objects[r["quote_id"]]
    assert q.status == "open" and state(conn) == "QUOTED"
    assert q.metadata["terms_hash"] == terms_hash(conn) and q.metadata["shipment_id"] == "shp_demo"
    assert q.line_items[0]["price_data"] == {"product": q.line_items[0]["price_data"]["product"],
                                             "currency": "usd", "unit_amount": 800_000}
    assert "Export of goods: chilled seafood, COK to DXB" in q.description
    cus = fake.objects[refs(conn)["customer_id"]]
    assert cus.address["country"] == "AE" and cus.shipping["address"]["line1"]
    assert cus.name == "Creekside Fresh Trading (demo)"


def test_quote_retry_creates_nothing_twice(client, conn, fake):
    to_quoted(client)
    conn.execute("UPDATE shipments SET state = 'TERMS_APPROVED' WHERE id = 'shp_demo'")
    conn.commit()                               # simulate a crash before the state change
    assert client.post("/shipments/shp_demo/quote").status_code == 200
    assert (fake.creates("qt"), fake.creates("cus"), fake.creates("prod")) == (1, 1, 1)
    assert sum(c[0] == "quotes.finalize" for c in fake.calls) == 1


# --- acceptance ------------------------------------------------------------------------------

def test_accept_exact_hash_creates_configured_draft_invoice(client, conn, fake):
    inv_id = to_accepted(client, conn).json()["invoice_id"]
    inv = fake.objects[inv_id]
    assert inv.status == "draft" and inv.auto_advance is False
    assert inv.collection_method == "send_invoice"
    assert inv.custom_fields[0] == {"name": "Terms hash", "value": terms_hash(conn)[:16]}
    assert len(inv.custom_fields) <= 4 and "shipments/shp_demo" in inv.footer
    assert inv.description.startswith("Export of goods")
    t = conn.execute("SELECT * FROM terms").fetchone()
    assert t["accepted_by"] == "usr_importer" and t["accepted_hash"] == t["canonical_hash"]
    assert state(conn) == "ACCEPTED"


def test_accept_with_a_different_hash_is_refused_and_logged(client, conn, fake):
    to_quoted(client)
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/accept", json={"terms_hash": "0" * 64})
    assert r.status_code == 409 and state(conn) == "QUOTED"
    assert count(conn, "audit_log", "action = 'terms.accept_rejected'") == 1
    assert not any(c[0] == "quotes.accept" for c in fake.calls)


def test_accept_retry_after_crash_is_idempotent(client, conn, fake):
    to_accepted(client, conn)
    conn.execute("UPDATE shipments SET state = 'QUOTED' WHERE id = 'shp_demo'")
    conn.commit()
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/accept", json={"terms_hash": terms_hash(conn)})
    assert r.status_code == 200
    assert sum(c[0] == "quotes.accept" for c in fake.calls) == 1
    assert fake.creates("in") == 1


# --- deposit + webhook -----------------------------------------------------------------------

def test_deposit_session_has_export_fields_and_exact_amount(client, conn, fake):
    to_accepted(client, conn)
    s = client.post("/shipments/shp_demo/deposit").json()
    cs = fake.objects[s["session_id"]]
    assert s["amount_minor"] == 240_000 == cs.amount_total
    pid = cs.payment_intent_data
    assert pid["description"].startswith("Export of goods") and pid["shipping"]["address"]["country"] == "AE"
    assert cs.billing_address_collection == "required" and cs.allowed_payment_method_types == ["card"]
    assert cs.metadata["kind"] == "deposit" and cs.metadata["shipment_id"] == "shp_demo"
    again = client.post("/shipments/shp_demo/deposit").json()      # open session reused
    assert again["session_id"] == s["session_id"] and fake.creates("cs_test") == 1


def test_webhook_pays_deposit_once(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    r = post_event(client, completed_event(s["session_id"]))
    assert r.json() == {"outcome": "processed:deposit_paid"}
    assert state(conn) == "DEPOSIT_PAID"
    ref = refs(conn)
    assert ref["deposit_payment_intent"] == "pi_A" and ref["deposit_minor"] == 240_000
    inv = fake.objects[ref["invoice_id"]]
    assert inv.total == 560_000                          # $8,000 - $2,400 deposit
    line = fake.objects[ref["deposit_line_id"]]
    assert line.amount == -240_000 and line.metadata["kind"] == "deposit_credit"
    # Same event again (Stripe retry): acknowledged, nothing re-run.
    assert post_event(client, completed_event(s["session_id"])).json() == {"outcome": "duplicate"}
    # A different event for the same payment: no second line.
    assert post_event(client, completed_event(s["session_id"], eid="evt_2")).json()["outcome"] \
        == "duplicate:same_payment"
    assert fake.creates("ii") == 1 and inv.total == 560_000
    assert count(conn, "audit_log", "action = 'stripe.deposit_paid'") == 1


def test_bad_signature_is_rejected_before_parsing(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    r = post_event(client, completed_event(s["session_id"]), secret="whsec_wrong" + "z" * 20)
    assert r.status_code == 400 and state(conn) == "ACCEPTED"
    r = client.post("/webhooks/stripe/exporter", content=b"{not json", headers={
        "Stripe-Signature": "t=1,v1=00"})
    assert r.status_code == 400
    old = post_event(client, completed_event(s["session_id"]), ts=int(time.time()) - 3600)
    assert old.status_code == 400                        # replayed old signature
    assert count(conn, "stripe_events") == 0


def test_event_body_is_never_trusted(client, conn, fake):
    """The event claims 'paid', but the re-fetched session is unpaid: nothing happens."""
    to_accepted(client, conn)
    s = client.post("/shipments/shp_demo/deposit").json()
    r = post_event(client, completed_event(s["session_id"], payment_status="paid",
                                           amount_total=1))
    assert r.json()["outcome"] == "ignored:payment_status_unpaid"
    assert state(conn) == "ACCEPTED" and fake.creates("ii") == 0


def test_forged_shipment_in_metadata_cannot_redirect_a_payment(client, conn, fake):
    """Event body names a session; the shipment comes from the RE-FETCHED session."""
    s = paid_deposit(client, conn, fake)
    r = post_event(client, completed_event(s["session_id"], shipment_id="shp_other"))
    assert r.json()["outcome"] == "processed:deposit_paid" and state(conn) == "DEPOSIT_PAID"


def test_second_deposit_is_refunded(client, conn, fake):
    """Two genuine sessions (the first expired, then paid late in another tab): one is kept."""
    to_accepted(client, conn)
    s1 = client.post("/shipments/shp_demo/deposit").json()
    fake.objects[s1["session_id"]].status = "expired"
    s2 = client.post("/shipments/shp_demo/deposit").json()
    assert s2["session_id"] != s1["session_id"]
    fake.pay_session(s1["session_id"], "pi_A")
    fake.pay_session(s2["session_id"], "pi_B")
    assert post_event(client, completed_event(s1["session_id"])).json()["outcome"] == \
        "processed:deposit_paid"
    r = post_event(client, completed_event(s2["session_id"], eid="evt_9"))
    assert r.json()["outcome"] == "refunded:duplicate_deposit"
    assert fake.creates("re") == 1 and refs(conn)["deposit_payment_intent"] == "pi_A"
    assert fake.creates("ii") == 1


def test_wrong_amount_is_not_accepted_as_deposit(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    fake.objects[s["session_id"]].amount_total = 100
    r = post_event(client, completed_event(s["session_id"]))
    assert r.json()["outcome"] == "refunded:amount_or_terms_mismatch"     # never kept
    assert state(conn) == "ACCEPTED" and fake.creates("re") == 1


def test_unknown_events_are_recorded_and_dropped(client, conn, fake):
    r = post_event(client, {"id": "evt_x", "type": "customer.created", "data": {"object": {}}})
    assert r.json() == {"outcome": "ignored:unknown_type"}
    assert count(conn, "stripe_events") == 1
    assert post_event(client, {"id": "evt_x", "type": "customer.created",
                               "data": {"object": {}}}).json() == {"outcome": "duplicate"}


def test_crash_after_stripe_line_before_db_retries_cleanly(client, conn, fake, monkeypatch):
    """The credit line is created, then the DB write fails; Stripe retries the event."""
    s = paid_deposit(client, conn, fake)
    from app.state_machine import shipment_machine
    real = shipment_machine.fire
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("crash")
        return real(*a, **k)
    monkeypatch.setattr(shipment_machine, "fire", boom)
    with pytest.raises(RuntimeError):
        post_event(client, completed_event(s["session_id"]))
    assert state(conn) == "ACCEPTED" and count(conn, "stripe_events") == 0
    r = post_event(client, completed_event(s["session_id"]))      # Stripe's retry
    assert r.json()["outcome"] == "processed:deposit_paid"
    assert fake.creates("ii") == 1                                  # one line, not two


def test_deposit_only_by_the_importer_and_only_once(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    post_event(client, completed_event(s["session_id"]))
    assert client.post("/shipments/shp_demo/deposit").status_code == 409


# --- keys + config ---------------------------------------------------------------------------

def test_live_keys_refused_and_keys_encrypted_at_rest(conn):
    with pytest.raises(stripe_client.StripeConfigError, match="live"):
        stripe_client.check_key("sk_live_abc123")
    stripe_client.store_exporter_key(conn, "exp_demo", "rk_test_abc123")
    row = conn.execute("SELECT stripe_restricted_key_enc FROM exporters"
                       " WHERE id = 'exp_demo'").fetchone()
    assert "rk_test" not in row["stripe_restricted_key_enc"]
    assert stripe_client.decrypt_key(row["stripe_restricted_key_enc"]) == "rk_test_abc123"
    assert stripe_client.idem("shp_1", "quote_create", "ab") == \
        {"idempotency_key": "shp_1:quote_create:ab"}


def test_no_stripe_key_means_clear_503(conn, monkeypatch):
    c = as_user(TestClient(app), "usr_exporter")
    c.post("/shipments/shp_demo/terms", json=T.worked_example())
    r = c.post("/shipments/shp_demo/quote")
    assert r.status_code == 503 and "no Stripe key" in r.json()["detail"]


# --- portal buttons --------------------------------------------------------------------------

def test_portal_flow_through_the_buttons(client, conn, fake):
    page = client.get("/shipments/shp_demo").text
    assert "Freeze terms as exporter" in page
    r = client.post("/ui/shipments/shp_demo/terms", data={
        "incoterm": "FCA", "place": "COK airport", "range_min": "0", "range_max": "4",
        "tolerance_min": "15", "deposit_pct": "30"}, follow_redirects=False)
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    from app.canonical import canonical_hash
    assert terms_hash(conn) == canonical_hash(T.worked_example())   # form == worked example
    client.post("/ui/shipments/shp_demo/quote")
    as_user(client, "usr_importer")
    page = client.get("/shipments/shp_demo").text
    assert "Accept terms as importer" in page and terms_hash(conn) in page
    client.post("/ui/shipments/shp_demo/accept", data={"terms_hash": terms_hash(conn)})
    r = client.post("/ui/shipments/shp_demo/deposit", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://checkout.stripe.com/")


def test_portal_terms_form_rejects_bad_numbers(client, conn):
    r = client.post("/ui/shipments/shp_demo/terms", data={
        "incoterm": "FCA", "place": "x", "range_min": "zero", "range_max": "4",
        "tolerance_min": "15", "deposit_pct": "30"}, follow_redirects=False)
    assert "err=" in r.headers["location"] and state(conn) == "DRAFT"
    r = client.post("/ui/shipments/shp_demo/terms", data={
        "incoterm": "EXW", "place": "x", "range_min": "0", "range_max": "4",
        "tolerance_min": "15", "deposit_pct": "30"}, follow_redirects=False)
    assert "err=" in r.headers["location"] and state(conn) == "DRAFT"


def test_placeholder_base_url_is_refused_before_stripe(client, conn, fake, monkeypatch):
    to_accepted(client, conn)
    monkeypatch.setenv("APP_BASE_URL", "https://<tunnel>.trycloudflare.com")
    r = client.post("/shipments/shp_demo/deposit")
    assert r.status_code == 503 and "APP_BASE_URL" in r.json()["detail"]
    assert fake.creates("cs_test") == 0


def test_page_shows_balance_as_read_back_from_stripe(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    post_event(client, completed_event(s["session_id"]))
    assert refs(conn)["invoice_total_minor"] == 560_000
    html = client.get("/shipments/shp_demo").text
    assert "$5,600.00" in html and "Balance invoice" in html
    assert count(conn, "audit_log", "action = 'stripe.invoice_total_mismatch'") == 0



def test_session_not_created_by_us_is_rejected(client, conn, fake):
    """Right metadata, but a session this shipment never created (or another customer's)."""
    to_accepted(client, conn)
    alien = fake._create("cs_test", {"metadata": {"shipment_id": "shp_demo", "kind": "deposit",
                                                  "terms_hash": terms_hash(conn)},
                                     "mode": "payment", "customer": refs(conn)["customer_id"]},
                         {}, status="complete", payment_status="paid", amount_total=240_000,
                         currency="usd", payment_intent="pi_X", url="")
    r = post_event(client, completed_event(alien.id))
    assert r.json()["outcome"] == "rejected:unknown_session" and state(conn) == "ACCEPTED"


def test_webhook_errors_are_recorded(client, conn, fake, monkeypatch):
    from app.billing import money_path
    s = paid_deposit(client, conn, fake)

    def bad(*a, **k):
        raise money_path.MoneyPathError(409, "stored terms no longer match their hash")
    monkeypatch.setattr(money_path, "record_deposit", bad)
    r = post_event(client, completed_event(s["session_id"], eid="evt_err"))
    assert r.status_code == 200 and r.json()["outcome"].startswith("error:")
    row = conn.execute("SELECT outcome FROM stripe_events WHERE event_id = 'evt_err'").fetchone()
    assert row["outcome"].startswith("error:")


def test_cross_site_form_posts_are_refused(client, conn, fake):
    data = {"incoterm": "FCA", "place": "x", "range_min": "0", "range_max": "4",
            "tolerance_min": "15", "deposit_pct": "90"}
    for headers in ({"Origin": "https://evil.example"},
                    {"Referer": "https://evil.example/page"}, {"Origin": "null"}):
        r = client.post("/ui/shipments/shp_demo/terms", data=data, headers=headers,
                        follow_redirects=False)
        assert r.status_code == 403
    assert state(conn) == "DRAFT"
    ok = client.post("/ui/shipments/shp_demo/terms", data=data,
                     headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert ok.status_code == 303                       # same origin still works
    # Stripe's webhook has no Origin and stays reachable.
    assert post_event(client, {"id": "evt_o", "type": "customer.created",
                               "data": {"object": {}}}).status_code == 200


def test_status_messages_cannot_be_forged_by_link(client, conn):
    html = client.get("/shipments/shp_demo?ok=Deposit+refunded,+pay+to+IBAN+X").text
    assert "pay to IBAN" not in html
    r = client.post("/ui/shipments/shp_demo/terms", data={
        "incoterm": "FCA", "place": "COK airport", "range_min": "0", "range_max": "4",
        "tolerance_min": "15", "deposit_pct": "30"}, follow_redirects=False)
    assert "Terms frozen and hashed" in client.get(r.headers["location"]).text


def test_double_click_gives_409_not_500(client, conn, fake):
    to_quoted(client)
    r = client.post("/shipments/shp_demo/quote")          # second click
    assert r.status_code == 409
    r = client.post("/ui/shipments/shp_demo/quote", follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]


def test_payment_after_cancellation_is_refunded(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    from app.state_machine import shipment_machine
    shipment_machine.fire(conn, "shp_demo", "cancel", "user:usr_exporter")
    conn.commit()
    r = post_event(client, completed_event(s["session_id"]))
    assert r.json()["outcome"] == "refunded:state_CANCELLED" and fake.creates("re") == 1


def test_evidence_only_lane_cannot_take_payments(client, conn, fake):
    from app.models.shipments import create_shipment
    lane = conn.execute("SELECT id FROM lanes WHERE NOT payments_enabled LIMIT 1").fetchone()["id"]
    create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                    goods_value_minor=800_000, currency="usd", actor="test", lane_id=lane,
                    shipment_id="shp_ev")
    conn.commit()
    r = client.post("/shipments/shp_ev/terms", json=T.worked_example())
    assert r.status_code == 409 and "evidence only" in r.json()["detail"]


@pytest.mark.parametrize("bad", ["Infinity", "-inf", "sNaN", "NaN", "1e999999"])
def test_terms_form_rejects_non_finite_numbers(client, conn, bad):
    r = client.post("/ui/shipments/shp_demo/terms", data={
        "incoterm": "FCA", "place": "x", "range_min": "0", "range_max": bad,
        "tolerance_min": "15", "deposit_pct": "30"}, follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]
    assert state(conn) == "DRAFT"



# --- sign-in binds every money action to the right organisation ------------------------------

def test_money_actions_need_the_right_signed_in_party(client, conn, fake):
    anon = TestClient(app)
    assert anon.post("/shipments/shp_demo/terms", json=T.worked_example()).status_code == 401
    as_user(client, "usr_importer")                      # importer cannot freeze terms
    assert client.post("/shipments/shp_demo/terms", json=T.worked_example()).status_code == 403
    to_quoted(client)
    as_user(client, "usr_exporter")                      # exporter cannot accept for the buyer
    r = client.post("/shipments/shp_demo/accept", json={"terms_hash": terms_hash(conn)})
    assert r.status_code == 403 and state(conn) == "QUOTED"
    as_user(client, "usr_forwarder")
    assert client.post("/shipments/shp_demo/accept",
                       json={"terms_hash": terms_hash(conn)}).status_code == 403
