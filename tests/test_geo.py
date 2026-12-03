"""Geofence engine: geometry and the pass/flag/fail decision (G6)."""

import math

import pytest

from app import geo

LAT0, LNG0 = 10.155, 76.387           # near COK; any location works
M_PER_DEG_LAT = math.radians(1) * geo.EARTH_RADIUS_M


def offset(lat, lng, north_m=0.0, east_m=0.0):
    return (lat + north_m / M_PER_DEG_LAT,
            lng + east_m / (M_PER_DEG_LAT * math.cos(math.radians(lat))))


def square(lat, lng, half_m):
    s, w = offset(lat, lng, -half_m, -half_m)
    n, e = offset(lat, lng, half_m, half_m)
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def e7(lat, lng):
    return round(lat * 1e7), round(lng * 1e7)


SQ = square(LAT0, LNG0, 100)          # 200 m x 200 m footprint
PLACE = {"id": "plc_t", "name": "Test terminal", "buffer_m": 150, "polygon_geojson": SQ}


# --- distance -----------------------------------------------------------------------------

def test_inside_is_zero():
    assert geo.distance_to_polygon_m(LAT0, LNG0, SQ) == 0.0


@pytest.mark.parametrize("north, east, expected", [
    (0, 300, 200), (0, -300, 200), (350, 0, 250), (-101, 0, 1), (200, 200, math.hypot(100, 100)),
])
def test_distance_outside(north, east, expected):
    lat, lng = offset(LAT0, LNG0, north, east)
    assert geo.distance_to_polygon_m(lat, lng, SQ) == pytest.approx(expected, abs=0.5)


def test_hole_counts_as_outside():
    outer = square(LAT0, LNG0, 200)["coordinates"][0]
    hole = square(LAT0, LNG0, 50)["coordinates"][0]
    poly = {"type": "Polygon", "coordinates": [outer, hole]}
    assert geo.distance_to_polygon_m(LAT0, LNG0, poly) == pytest.approx(50, abs=0.5)
    lat, lng = offset(LAT0, LNG0, 100, 0)
    assert geo.distance_to_polygon_m(lat, lng, poly) == 0.0


def test_multipolygon_uses_nearest_part():
    far = square(*offset(LAT0, LNG0, 0, 2000), 50)
    mp = {"type": "MultiPolygon", "coordinates": [SQ["coordinates"], far["coordinates"]]}
    lat, lng = offset(LAT0, LNG0, 0, 1900)
    assert geo.distance_to_polygon_m(lat, lng, mp) == pytest.approx(50, abs=0.5)


def test_area():
    assert geo.area_m2(SQ) == pytest.approx(40_000, rel=1e-3)


@pytest.mark.parametrize("lat", [-1.3, 25.25, 52.3])   # Nairobi, Dubai, Amsterdam latitudes
def test_distance_matches_haversine(lat):
    poly = square(lat, 10.0, 50)
    plat, plng = offset(lat, 10.0, 0, 1050)   # 1 km east of the east edge
    assert geo.distance_to_polygon_m(plat, plng, poly) == pytest.approx(1000, abs=1)


# --- decision -----------------------------------------------------------------------------

@pytest.mark.parametrize("east_m, acc, result", [
    (0, 20, "pass"),          # inside
    (190, 30, "pass"),        # 90 m out + 30 acc = 120 <= 150
    (229, 20, "pass"),        # 129 + 20 = 149: just inside (e7 rounding moves points ~1 cm)
    (240, 20, "flag"),        # 140 m out, circle straddles 150
    (300, 20, "fail"),        # 200 - 20 = 180 > 150
    (2000, 100, "fail"),      # far away, even with max accuracy
    (0, 101, "flag"),         # accuracy too poor even when inside
])
def test_check_decision(east_m, acc, result):
    lat, lng = offset(LAT0, LNG0, 0, east_m)
    r = geo.check(*e7(lat, lng), acc, [PLACE])
    assert r.result == result, r


def test_check_picks_nearest_place():
    other = {"id": "plc_far", "name": "Far", "buffer_m": 150,
             "polygon_geojson": square(*offset(LAT0, LNG0, 0, 5000), 100)}
    r = geo.check(*e7(LAT0, LNG0), 10, [other, PLACE])
    assert r.result == "pass" and r.place_id == "plc_t"


@pytest.mark.parametrize("lat_e7, lng_e7, acc, places, reason", [
    (101550000, 763870000, 10, [], "no verified place"),
    (None, None, 10, [PLACE], "no GPS fix"),
    (101550000, 763870000, None, [PLACE], "accuracy missing"),
])
def test_missing_inputs_flag_never_pass(lat_e7, lng_e7, acc, places, reason):
    r = geo.check(lat_e7, lng_e7, acc, places)
    assert r.result == "flag" and reason in r.reason


# --- polygon validation -------------------------------------------------------------------

def test_valid_polygon():
    assert geo.validate_polygon(SQ, 1e6) == []


@pytest.mark.parametrize("poly, problem", [
    ({"type": "Point", "coordinates": [0, 0]}, "Polygon or MultiPolygon"),
    ({"type": "Polygon", "coordinates": [[[0, 0], [0, 0.001], [0.001, 0]]]}, "fewer than 4"),
    ({"type": "Polygon", "coordinates": [[[0, 0], [0, 0.001], [0.001, 0.001], [0.001, 0]]]},
     "not closed"),
    ({"type": "Polygon", "coordinates": [[[0, 0], [0.001, 0.001], [0.001, 0], [0, 0.001],
                                          [0, 0]]]}, "self-intersects"),
    ({"type": "Polygon", "coordinates": [[[200, 0], [200, 1], [201, 1], [200, 0]]]},
     "out of range"),
])
def test_invalid_polygons(poly, problem):
    errs = geo.validate_polygon(poly, 1e9)
    assert any(problem in e for e in errs), errs


def test_area_limit():
    assert any("exceeds" in e for e in geo.validate_polygon(square(LAT0, LNG0, 1000), 1e6))
