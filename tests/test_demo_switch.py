"""Demo: switch between the four accounts without passwords (DEMO_MODE only)."""

import dataclasses

from app.scans import routes as scan_routes
from app.web import routes as web_routes
from test_finalise import client, fake  # noqa: F401 (fixtures)


def demo(monkeypatch, on=True):
    for mod in (scan_routes, web_routes):
        monkeypatch.setattr(mod, "settings", dataclasses.replace(mod.settings, demo_mode=on))


def test_switch_between_all_four_without_a_password(client, conn, monkeypatch):
    demo(monkeypatch)
    client.cookies.clear()
    page = client.get("/login").text
    assert "Continue as Exporter" in page and 'type="password"' not in page
    for party, uid in (("exporter", "usr_exporter"), ("importer", "usr_importer"),
                       ("forwarder", "usr_forwarder"), ("admin", "usr_admin")):
        r = client.post("/demo/as", data={"party": party, "next": "/shipments"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/shipments"
        page = client.get("/shipments").text
        assert f'value="{party}" aria-current="true"' in page, party
    r = client.post("/demo/as", data={"party": "importer", "next": "/login"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"                       # never back to the sign-in page
    r = client.post("/demo/as", data={"party": "exporter", "next": "//evil.example"},
                    follow_redirects=False)
    assert not r.headers["location"].startswith("//")         # no open redirect


def test_off_outside_demo_mode(client, conn, monkeypatch):
    demo(monkeypatch, on=False)
    client.cookies.clear()
    assert client.post("/demo/as", data={"party": "admin"}, follow_redirects=False
                       ).status_code == 404
    page = client.get("/login").text
    assert 'type="password"' in page and "Continue as" not in page
    assert client.post("/demo/as", data={"party": "root"}).status_code == 404


def test_handover_scan_has_the_demo_awb_built_in(client, conn, monkeypatch):
    """Asked for (2026-12-05): the air waybill is always there for demo shipments."""
    from app import awb
    from app.demo.replay import demo_awb
    from evidence_kit import as_user
    conn.execute("UPDATE shipments SET state = 'IN_EXPORTER_LEG' WHERE id = 'shp_demo'")
    conn.commit()
    as_user(client, "usr_forwarder")
    demo(monkeypatch)
    page = client.get("/scan/shp_demo").text
    expected = demo_awb("shp_demo")
    assert awb.normalise(expected) == expected                      # valid check digit
    assert f'id="awb" type="text" inputmode="numeric" placeholder="176-12345675" value="{expected}"' in page
    assert "filled in for you" in page
    demo(monkeypatch, on=False)
    page = client.get("/scan/shp_demo").text
    assert 'value=""' in page and "filled in for you" not in page    # real use: from paperwork
