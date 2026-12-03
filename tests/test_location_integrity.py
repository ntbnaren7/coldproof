"""Location integrity (G6b): attacks on GPS presence are flagged, failed or rejected."""

import json
from pathlib import Path

import psycopg
import pytest

from app import demo_location, reference
from app import location_integrity as li

REF = Path(__file__).resolve().parent.parent / "seed" / "reference"
PLACES = {p["id"]: p for p in json.loads((REF / "places.json").read_text())}
NOW_MS = 1_764_900_000_000


def real_trace(place_id="plc_cok_cargo", seed=1, end_ms=NOW_MS - 2_000):
    return demo_location.trace(PLACES[place_id], end_ms, seed=seed)


def assess(**kw):
    args = dict(source="device_gps", fixes=real_trace(), server_received_ms=NOW_MS,
                demo_mode=False, shipment_is_demo=False, actor_party="forwarder",
                network_country="IN", expected_country="IN", prev_ground_scan=None)
    args.update(kw)
    return li.assess(**args)


def signal(result, code):
    return next(s for s in result.signals if s.code == code)


def test_live_trace_passes():
    r = assess()
    assert r.result == "pass", r.as_dict()
    assert not r.simulated


# --- S1 simulation policy: the demo path cannot be used by customers -------------------------

@pytest.mark.parametrize("demo_mode, is_demo, party, why", [
    (False, True, "admin", "disabled on this server"),        # production server
    (True, False, "admin", "only allowed on demo shipments"),  # real shipment
    (True, True, "exporter", "only an admin"),                 # customer tries it
    (True, True, "importer", "only an admin"),
    (True, True, "forwarder", "only an admin"),
])
def test_simulation_rejected_outside_policy(demo_mode, is_demo, party, why):
    with pytest.raises(li.SimulationNotAllowed, match=why):
        assess(source="simulated", demo_mode=demo_mode, shipment_is_demo=is_demo,
               actor_party=party)


def test_simulation_allowed_only_for_admin_on_demo_shipment_and_is_labelled():
    r = assess(source="simulated", demo_mode=True, shipment_is_demo=True, actor_party="admin")
    assert r.result == "pass" and r.simulated
    assert "SIMULATED" in signal(r, "S1").reason


def test_unknown_source_rejected():
    with pytest.raises(li.SimulationNotAllowed):
        assess(source="manual_entry")


# --- S2..S5 the trace itself ---------------------------------------------------------------

def test_single_point_is_flagged():
    r = assess(fixes=real_trace()[:1])
    assert r.result == "flag" and signal(r, "S2").result == "flag"


def test_trace_too_short_is_flagged():
    fixes = real_trace()
    for i, f in enumerate(fixes):
        f["t_ms"] = NOW_MS - 3_000 + i * 200
    assert signal(assess(fixes=fixes), "S2").result == "flag"


def test_mock_location_zero_jitter_is_flagged():
    """Mock-location apps / devtools sensors return the same point and accuracy every time."""
    base = real_trace()[0]
    fixes = [dict(base, t_ms=NOW_MS - 10_000 + i * 2_000) for i in range(6)]
    r = assess(fixes=fixes)
    assert r.result == "flag" and "mock" in signal(r, "S3").reason


def test_teleporting_fixes_are_flagged():
    fixes = real_trace()
    fixes[3] = dict(fixes[3], lat_e7=fixes[3]["lat_e7"] + 50_000)   # ~550 m jump in 2 s
    assert signal(assess(fixes=fixes), "S4").result == "flag"


def test_replayed_old_trace_fails():
    """A trace recorded at the terminal yesterday and replayed today."""
    r = assess(fixes=real_trace(end_ms=NOW_MS - 86_400_000))
    assert r.result == "fail" and signal(r, "S5").result == "fail"


def test_future_timestamps_flagged():
    assert signal(assess(fixes=real_trace(end_ms=NOW_MS + 600_000)), "S5").result == "flag"


# --- S6 network country --------------------------------------------------------------------

def test_network_country_mismatch_flagged():
    r = assess(network_country="AE", expected_country="IN")
    assert r.result == "flag" and signal(r, "S6").result == "flag"


def test_network_country_absent_is_not_counted():
    assert signal(assess(network_country=None), "S6").result == "pass"


# --- S7 travel physics ---------------------------------------------------------------------

def test_impossible_travel_fails():
    """Packhouse (Aroor) -> COK cargo is ~33 km; a handover 5 minutes after dispatch is impossible."""
    pk = demo_location.place_anchor(PLACES["plc_demo_packhouse"])
    prev = {"lat_e7": round(pk[0] * 1e7), "lng_e7": round(pk[1] * 1e7),
            "received_s": NOW_MS // 1000 - 300, "kind": "dispatch"}
    r = assess(prev_ground_scan=prev)
    assert r.result == "fail" and "needs at least" in signal(r, "S7").reason


def test_possible_travel_passes():
    pk = demo_location.place_anchor(PLACES["plc_demo_packhouse"])
    prev = {"lat_e7": round(pk[0] * 1e7), "lng_e7": round(pk[1] * 1e7),
            "received_s": NOW_MS // 1000 - 2 * 3600, "kind": "dispatch"}
    assert signal(assess(prev_ground_scan=prev), "S7").result == "pass"


# --- simulated traces still meet the geofence + trace checks (demo realism) ----------------

@pytest.mark.parametrize("kind, awb, place_id", [
    ("dispatch", None, "plc_demo_packhouse"),
    ("handover", "176-12345675", "plc_cok_cargo"),
    ("collection", "176-12345675", "plc_dxb_ek_skycargo"),
    ("delivery", None, "plc_demo_cold_store"),
])
def test_demo_traces_pass_geofence(conn, kind, awb, place_id):
    s = conn.execute("SELECT * FROM shipments WHERE id = 'shp_demo'").fetchone()
    for f in demo_location.trace(PLACES[place_id], NOW_MS, seed=7):
        r = reference.geofence_scan(conn, s, kind, f["lat_e7"], f["lng_e7"], f["accuracy_m"], awb)
        assert r.result == "pass", r


def test_demo_trace_is_deterministic():
    p = PLACES["plc_cok_cargo"]
    assert demo_location.trace(p, NOW_MS, seed=3) == demo_location.trace(p, NOW_MS, seed=3)
    assert demo_location.trace(p, NOW_MS, seed=3) != demo_location.trace(p, NOW_MS, seed=4)


# --- database backstops --------------------------------------------------------------------

def _insert_cp(conn, sid, source):
    conn.execute("INSERT INTO devices (id, public_key_pem) VALUES ('lg-1', 'PEM')"
                 " ON CONFLICT DO NOTHING")
    conn.execute(
        "INSERT INTO checkpoints (id, shipment_id, kind, device_id, chain_seq, chain_head,"
        " logger_ts, challenge_code, user_id, location_source)"
        " VALUES (%s, %s, 'dispatch', 'lg-1', 1, 'h', 0, 'c', 'usr_admin', %s)",
        (f"cp_{sid}", sid, source))


def test_db_rejects_simulated_scan_on_real_shipment(conn):
    from app.models.shipments import create_shipment
    real = create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                           goods_value_minor=100, currency="usd", actor="test",
                           lane_id="lane_cok_dxb_seafood")
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException, match="non-demo"):
        _insert_cp(conn, real["id"], "simulated")
    conn.rollback()
    _insert_cp(conn, "shp_demo", "simulated")      # demo shipment: allowed
    conn.commit()


def test_is_demo_cannot_be_flipped(conn):
    with pytest.raises(psycopg.errors.RaiseException, match="is_demo"):
        conn.execute("UPDATE shipments SET is_demo = false WHERE id = 'shp_demo'")
    conn.rollback()
