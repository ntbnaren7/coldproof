"""Seeded reference data is traceable, internally consistent, and drives the geofence correctly."""

import json
import math
import re
from datetime import timedelta
from pathlib import Path

import pytest

from app import geo, reference
from app.models.shipments import InvalidShipment, create_shipment

REF = Path(__file__).resolve().parent.parent / "seed" / "reference"
PLACES = json.loads((REF / "places.json").read_text())


def centroid(polygon):
    pts = [p for poly in geo._rings(polygon) for p in poly[0][:-1]]
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


def e7(lat, lng):
    return round(lat * 1e7), round(lng * 1e7)


def km_between(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(a))


def shipment(conn, sid="shp_demo"):
    return conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()


# --- traceability + sanity of every place ---------------------------------------------------

@pytest.mark.parametrize("p", PLACES, ids=[p["id"] for p in PLACES])
def test_place_is_traceable_and_valid(p):
    assert p["source"] == "osm"
    assert re.fullmatch(r"way/\d+(,way/\d+)*", p["source_ref"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["fetched_on"])
    limit = geo.MAX_TERMINAL_AREA_M2 if p["kind"] == "cargo_terminal" else geo.MAX_PREMISES_AREA_M2
    assert geo.validate_polygon(p["polygon_geojson"], limit) == []
    assert 0 <= p["buffer_m"] <= 300
    assert p["notes"]


def test_terminals_sit_at_their_airport(conn):
    """Guards against a wrong OSM id: each terminal must be within 4 km of its airport."""
    airports = {a["iata"]: a for a in conn.execute("SELECT * FROM airports")}
    for p in PLACES:
        if p["kind"] != "cargo_terminal":
            continue
        a = airports[p["airport_iata"]]
        lat, lng = centroid(p["polygon_geojson"])
        assert km_between(lat, lng, a["lat_e7"] / 1e7, a["lng_e7"] / 1e7) < 4, p["id"]


def test_demo_premises_are_near_the_demo_lane(conn):
    by_id = {p["id"]: p for p in PLACES}
    for pid, iata, max_km in [("plc_demo_packhouse", "COK", 60), ("plc_demo_cold_store", "DXB", 25)]:
        a = conn.execute("SELECT * FROM airports WHERE iata = %s", (iata,)).fetchone()
        lat, lng = centroid(by_id[pid]["polygon_geojson"])
        assert km_between(lat, lng, a["lat_e7"] / 1e7, a["lng_e7"] / 1e7) < max_km


def test_unverified_places_are_never_used(conn):
    unverified = conn.execute("SELECT id FROM places WHERE verified_at IS NULL").fetchall()
    assert {r["id"] for r in unverified} == {"plc_dxb_dnata_freightgate"}


# --- demo lane COK -> DXB -------------------------------------------------------------------

def test_demo_shipment_is_on_demo_lane(conn):
    s = shipment(conn)
    assert (s["lane_id"], s["origin_iata"], s["dest_iata"]) == \
        ("lane_cok_dxb_seafood", "COK", "DXB")


@pytest.mark.parametrize("kind, awb, expected", [
    ("dispatch", None, {"plc_demo_packhouse"}),
    ("handover", "176-12345675", {"plc_cok_cargo"}),        # Emirates at COK: CIAL terminal
    ("collection", "176-12345675", {"plc_dxb_ek_skycargo"}),
    ("delivery", None, {"plc_demo_cold_store"}),
    ("collection", "141-00000000", set()),                    # flydubai at DXB: unverified -> none
    ("handover", "176-12345674", set()),                      # bad check digit -> none
])
def test_expected_places(conn, kind, awb, expected):
    places = reference.expected_places(conn, shipment(conn), kind, awb)
    assert {p["id"] for p in places} == expected


def _at(place_id):
    p = next(p for p in PLACES if p["id"] == place_id)
    return e7(*centroid(p["polygon_geojson"]))


@pytest.mark.parametrize("kind, awb, where, result", [
    ("dispatch", None, "plc_demo_packhouse", "pass"),
    ("handover", "176-12345675", "plc_cok_cargo", "pass"),
    ("collection", "176-12345675", "plc_dxb_ek_skycargo", "pass"),
    ("delivery", None, "plc_demo_cold_store", "pass"),
    # The attacks G6 exists for:
    ("handover", "176-12345675", "plc_demo_packhouse", "fail"),     # handover faked at packhouse
    ("collection", "176-12345675", "plc_cok_cargo", "fail"),        # collection faked in India
    ("delivery", None, "plc_dxb_ek_skycargo", "fail"),              # delivery faked at airport
    ("collection", "141-00000000", "plc_dxb_dnata_freightgate", "flag"),  # no verified place
])
def test_geofence_on_demo_lane(conn, kind, awb, where, result):
    lat_e7, lng_e7 = _at(where)
    r = reference.geofence_scan(conn, shipment(conn), kind, lat_e7, lng_e7, 15, awb)
    assert r.result == result, r


def test_elsewhere_on_the_airport_is_not_the_cargo_terminal(conn):
    """A point inside the COK aerodrome but ~1.6 km east of the cargo terminal must fail:
    being 'at the airport' is not enough for a handover."""
    point = e7(10.1530, 76.4020)
    r = reference.geofence_scan(conn, shipment(conn), "handover", *point, 20, "176-12345675")
    assert r.result == "fail" and r.distance_m > 1000


# --- routes, flights, carrier events ----------------------------------------------------------

def test_only_researched_route_is_verified(conn):
    rows = conn.execute("SELECT * FROM routes").fetchall()
    assert {(r["origin_iata"], r["dest_iata"]) for r in rows if r["verified"]} == {("COK", "DXB")}
    for r in rows:
        assert r["min_block_s"] <= r["typical_block_s"] <= r["max_block_s"]
        if not r["verified"]:
            assert r["source"].startswith("ESTIMATE")


def _template_feed(conn):
    from app.carrier import feed
    feed.insert_mock_feed(conn, "176-12345675", feed.TEMPLATE_DISPATCH)


def test_mock_flight_fits_verified_route(conn):
    _template_feed(conn)
    route = conn.execute("SELECT * FROM routes WHERE origin_iata = 'COK'"
                         " AND dest_iata = 'DXB'").fetchone()
    f = conn.execute("SELECT * FROM flights WHERE awb_number = '176-12345675'").fetchone()
    for dep, arr in [(f["sched_dep"], f["sched_arr"]), (f["actual_dep"], f["actual_arr"])]:
        block = (arr - dep).total_seconds()
        assert route["min_block_s"] <= block <= route["max_block_s"]


def test_carrier_events_are_ordered_and_match_flight(conn):
    _template_feed(conn)
    ev = {r["status_code"]: r for r in conn.execute(
        "SELECT * FROM carrier_events WHERE awb_number = '176-12345675'")}
    order = ["RCS", "DEP", "ARR", "RCF", "DLV"]
    times = [ev[c]["event_at"] for c in order]
    assert times == sorted(times)
    assert ev["RCS"]["station"] == "COK" and ev["DLV"]["station"] == "DXB"
    f = conn.execute("SELECT * FROM flights WHERE awb_number = '176-12345675'").fetchone()
    assert ev["DEP"]["event_at"] == f["actual_dep"] and ev["ARR"]["event_at"] == f["actual_arr"]
    assert f["sched_dep"] - ev["RCS"]["event_at"] >= timedelta(hours=2)   # acceptance cut-off


# --- lanes ---------------------------------------------------------------------------------

def test_lanes_are_consistent(conn):
    lanes = conn.execute(
        "SELECT l.*, o.country AS oc, d.country AS dc FROM lanes l"
        " JOIN airports o ON o.iata = l.origin_iata JOIN airports d ON d.iata = l.dest_iata"
    ).fetchall()
    assert len(lanes) >= 5
    assert len({l["origin_country"] for l in lanes}) >= 3
    for l in lanes:
        assert l["origin_country"] == l["oc"] and l["dest_country"] == l["dc"]
        assert l["origin_country"] != l["dest_country"]          # export lanes only
        if l["payments_enabled"]:
            assert l["origin_country"] == "IN"                    # this build's Stripe setup


def test_create_shipment_with_lane(conn):
    s = create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                        goods_value_minor=100, currency="EUR", actor="test",
                        lane_id="lane_blr_ams_flowers")
    assert (s["origin_iata"], s["dest_iata"], s["currency"]) == ("BLR", "AMS", "eur")
    with pytest.raises(InvalidShipment):
        create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                        goods_value_minor=100, currency="usd", actor="test", lane_id="lane_nope")
