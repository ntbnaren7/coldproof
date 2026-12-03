"""Console UI: plain-language shipment page; invoice and payment link only for the parties."""

from test_finalise import (client, delivered, fake, finalise_now, lg,  # noqa: F401 (fixtures)
                           state)
from evidence_kit import as_user


def test_every_page_renders(client, conn):
    as_user(client, "usr_admin")
    for p in ("/", "/shipments", "/shipments/shp_demo", "/lanes", "/places", "/audit",
              "/outbox", "/scan"):
        r = client.get(p)
        assert r.status_code == 200, p
        assert "/static/console.css" in r.text and 'class="ui-console"' in r.text


def test_shipment_tells_each_party_what_is_next(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_importer")
    html = client.get("/shipments/shp_demo").text
    assert "Settlement under review" in html and "Raise a formal query" in html
    assert "$4,960.00" in html and "95 min out of range" in html
    finalise_now(client)
    as_user(client, "usr_importer")
    html = client.get("/shipments/shp_demo").text
    assert "Pay invoice" in html and "Invoice issued" in html


def test_invoice_and_payment_link_hidden_from_others(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    finalise_now(client)
    for who in (None, "usr_forwarder"):
        client.cookies.clear()
        if who:
            as_user(client, who)
        html = client.get("/shipments/shp_demo").text
        assert "invoice.stripe.com" not in html and "Balance invoice" not in html
        assert "End review now" not in html
