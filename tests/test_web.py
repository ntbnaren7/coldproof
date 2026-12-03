"""Portal pages and JSON endpoints, against the seeded test database."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "web" / "templates"
PLACES = {p["id"]: p for p in json.loads(
    (Path(__file__).resolve().parent.parent / "seed" / "reference" / "places.json").read_text())}


@pytest.fixture
def client(conn):
    return TestClient(app)


@pytest.mark.parametrize("path, text", [
    ("/", "Ledger integrity"),
    ("/shipments", "shp_demo"),
    ("/shipments/shp_demo", "Where each scan must happen"),
    ("/lanes", "Flight-time window per route"),
    ("/places", "Test a scan location"),
    ("/audit", "Chain verified"),
])
def test_pages_render(client, path, text):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    assert text in r.text
    assert "<title>" in r.text


def test_dashboard_shows_real_counts(client):
    html = client.get("/").text
    assert "Kayal Coast Seafoods" in html
    assert re.search(r'<div class="value num">1</div>', html)        # one seeded shipment


@pytest.mark.parametrize("query, present", [
    ("origin=IN", True), ("dest=AE", True), ("lane=lane_cok_dxb_seafood", True),
    ("origin=KE", False), ("dest=NL", False), ("state=SETTLED", False), ("state=DRAFT", True),
])
def test_shipment_filters(client, query, present):
    r = client.get(f"/ui/shipments?{query}")
    assert r.status_code == 200
    assert ("shp_demo" in r.text) is present
    if not present:
        assert "No shipments match" in r.text


@pytest.mark.parametrize("query", ["origin=XX", "state=HACKED", "lane=lane_nope",
                                   "origin=IN'%20OR%201=1--"])
def test_unknown_filter_values_rejected(client, query):
    assert client.get(f"/ui/shipments?{query}").status_code == 400


def test_shipment_detail(client):
    html = client.get("/shipments/shp_demo").text
    assert "Demo shipment" in html
    assert "Emirates SkyCargo" not in html          # no AWB yet: resolved at handover
    assert "Demo packhouse" in html and "Demo cold store" in html
    assert "No logger paired" in html and "Live preview" in html
    assert client.get("/shipments/shp_missing").status_code == 404


def test_html_is_escaped(client, conn):
    conn.execute("UPDATE importers SET name = '<script>alert(1)</script>' WHERE id = 'imp_demo'")
    conn.commit()
    html = client.get("/shipments").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_network_api(client):
    d = client.get("/api/network").json()
    assert len(d["lanes"]) == 6 and len(d["airports"]) == 9
    cok = next(l for l in d["lanes"] if l["id"] == "lane_cok_dxb_seafood")
    assert cok["route_verified"] and cok["payments_enabled"]


def test_places_api(client):
    fc = client.get("/api/places").json()
    assert fc["type"] == "FeatureCollection" and len(fc["features"]) == len(PLACES)
    unverified = [f["properties"]["id"] for f in fc["features"] if not f["properties"]["verified"]]
    assert unverified == ["plc_dxb_dnata_freightgate"]


def _anchor(pid):
    ring = PLACES[pid]["polygon_geojson"]
    ring = ring["coordinates"][0] if ring["type"] == "Polygon" else ring["coordinates"][0][0]
    pts = ring[:-1]
    return round(sum(p[1] for p in pts) / len(pts) * 1e7), round(sum(p[0] for p in pts) / len(pts) * 1e7)


@pytest.mark.parametrize("kind, where, result", [
    ("handover", "plc_cok_cargo", "pass"),
    ("handover", "plc_demo_packhouse", "fail"),
    ("collection", "plc_dxb_ek_skycargo", "pass"),
    ("delivery", "plc_dxb_ek_skycargo", "fail"),
])
def test_geofence_probe(client, kind, where, result):
    lat, lng = _anchor(where)
    r = client.post("/api/geofence/check", json={
        "shipment_id": "shp_demo", "kind": kind, "lat_e7": lat, "lng_e7": lng,
        "accuracy_m": 15, "awb": "176-12345675"})
    assert r.status_code == 200 and r.json()["result"] == result, r.json()


@pytest.mark.parametrize("body", [
    {"shipment_id": "shp_demo", "kind": "teleport", "lat_e7": 0, "lng_e7": 0, "accuracy_m": 5},
    {"shipment_id": "shp_demo", "kind": "handover", "lat_e7": 10**10, "lng_e7": 0, "accuracy_m": 5},
    {"shipment_id": "shp_demo", "kind": "handover", "lat_e7": 0, "lng_e7": 0, "accuracy_m": -1},
])
def test_geofence_probe_validates_input(client, body):
    assert client.post("/api/geofence/check", json=body).status_code == 422


def test_geofence_probe_unknown_shipment(client):
    r = client.post("/api/geofence/check", json={"shipment_id": "nope", "kind": "handover",
                                                 "lat_e7": 0, "lng_e7": 0, "accuracy_m": 5})
    assert r.status_code == 404


def test_audit_page_shows_broken_chain(client, conn, owner_conn):
    owner_conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    try:
        owner_conn.execute("UPDATE audit_log SET actor = 'insider' WHERE seq = 1")
    finally:
        owner_conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")
    html = client.get("/audit").text
    assert "Chain broken at entry #1" in html
    assert "Chain broken" in client.get("/").text


def test_password_protection(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cret-pass")
    assert client.get("/").status_code == 401
    assert client.get("/", auth=("any", "wrong")).status_code == 401
    assert client.get("/", auth=("any", "s3cret-pass")).status_code == 200
    assert client.get("/healthz").status_code == 200


def test_external_assets_are_pinned_and_allowlisted():
    allowed = ("https://cdnjs.cloudflare.com/", "https://unpkg.com/")
    for path in TEMPLATES.rglob("*.html"):
        for url in re.findall(r'(?:src|href)="(https?://[^"]+)"', path.read_text()):
            if "openstreetmap.org" in url:
                continue          # plain links to map sources, not loaded assets
            assert url.startswith(allowed), (path.name, url)
            assert re.search(r"[@/]\d+\.\d+\.\d+/", url), f"unpinned asset {url} in {path.name}"


# --- place mode: every footprint is testable --------------------------------------------------

def _offset_e7(lat_e7, lng_e7, east_m):
    import math
    return lat_e7, lng_e7 + round(east_m / (111_320 * math.cos(math.radians(lat_e7 / 1e7))) * 1e7)


@pytest.mark.parametrize("pid", sorted(PLACES))
def test_every_place_passes_inside_and_fails_far_away(client, pid):
    lat, lng = _anchor(pid)
    inside = client.post("/api/geofence/check", json={
        "place_id": pid, "lat_e7": lat, "lng_e7": lng, "accuracy_m": 15}).json()
    far = client.post("/api/geofence/check", json={
        "place_id": pid, **dict(zip(("lat_e7", "lng_e7"), _offset_e7(lat, lng, 3000))),
        "accuracy_m": 15}).json()
    if PLACES[pid]["verified"]:
        assert inside["result"] == "pass", inside
        assert far["result"] == "fail", far
        assert inside["expected_places"] == [pid]
    else:   # unverified places are never used, wherever you stand
        assert inside["result"] == "flag" and far["result"] == "flag"
        assert "no verified place" in inside["reason"]


@pytest.mark.parametrize("ids, status", [
    ({}, 422),
    ({"place_id": "plc_cok_cargo", "shipment_id": "shp_demo"}, 422),
    ({"place_id": "plc_nope"}, 404),
])
def test_probe_target_validation(client, ids, status):
    r = client.post("/api/geofence/check", json={**ids, "lat_e7": 0, "lng_e7": 0, "accuracy_m": 5})
    assert r.status_code == status


def test_pct_filter():
    from app.web.routes import TEMPLATES
    pct = TEMPLATES.env.filters["pct"]
    assert (pct(800), pct(0), pct(125), pct(1250), pct(3000)) == ("8%", "0%", "1.25%", "12.5%",
                                                                  "30%")
