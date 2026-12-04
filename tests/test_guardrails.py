"""Step 9: guardrails G5 (near-copy photos), G7 (airline records), G8 (flight plausibility),
G9 (physics), and the HANDOFF 18.2 attack table: every attack ends in manual review, never in a
payout. Attacks already covered elsewhere are listed at the bottom with their test."""

from datetime import UTC, datetime

import pytest

from app.carrier import feed as F
from app.demo import replay as rp
from test_ingest import count
from test_replay import admin, client, fake, to_deposit_paid  # noqa: F401 (fixtures)
from test_money_path import state

T0 = F.TEMPLATE_DISPATCH
RCS = T0 + 2 * 3600 + 10 * 60          # 00:40 next day
DLV = T0 + 12 * 3600 + 50 * 60         # 11:20
EVENTS = [{"status_code": c, "station": st, "event_at": datetime.fromtimestamp(t, UTC)}
          for c, st, t in (("RCS", "COK", RCS), ("DLV", "DXB", DLV))]
FLIGHT = {"flight_no": "EK531", "sched_dep": None, "sched_arr": None,
          "actual_dep": datetime.fromtimestamp(T0 + 5 * 3600 + 52 * 60, UTC),
          "actual_arr": datetime.fromtimestamp(T0 + 9 * 3600 + 45 * 60, UTC)}
ROUTE = {"min_block_s": 3 * 3600, "max_block_s": 5 * 3600}


def results(checks):
    return {(c.guardrail, c.kind): c.result for c in checks}


# --- G7 airline records ------------------------------------------------------------------------

def test_g7_scans_matching_the_airline_pass():
    r = F.g7({"handover": RCS + 300, "collection": DLV + 300}, EVENTS, "COK", "DXB", 3600,
             "176-1")
    assert results(r) == {("G7", "handover"): "pass", ("G7", "collection"): "pass"}
    assert "5 min after" in r[0].why


@pytest.mark.parametrize("handover, why", [
    (RCS - 102 * 60, "1 h 42 min before"),      # forged: warm truck spell pushed onto the airline
    (RCS + 3 * 3600, "3 h 00 min after"),       # HANDOFF 18.2: moved 3 h later
])
def test_g7_moved_handover_is_flagged(handover, why):
    r = F.g7({"handover": handover}, EVENTS, "COK", "DXB", 3600, "176-1")
    assert r[0].result == "flag" and why in r[0].why and "tolerance" in r[0].why


def test_g7_no_airline_record_or_wrong_station_cannot_be_corroborated():
    assert F.g7({"handover": RCS}, [], "COK", "DXB", 3600, "176-1")[0].result == "flag"
    assert F.g7({"handover": RCS}, EVENTS, "TRV", "DXB", 3600, "176-1")[0].result == "flag"
    assert F.g7({"handover": RCS}, EVENTS, "COK", "DXB", 3600, None)[0].result == "flag"


def test_g7_tolerance_comes_from_the_terms():
    assert F.g7({"handover": RCS + 1800}, EVENTS, "COK", "DXB", 900, "176-1")[0].result == "flag"
    assert F.g7({"handover": RCS + 1800}, EVENTS, "COK", "DXB", 3600, "176-1")[0].result == "pass"


# --- G8 flight plausibility -------------------------------------------------------------------

def test_g8_plausible_timeline_passes():
    r = F.g8({"handover": RCS, "collection": DLV}, FLIGHT, ROUTE, "176-1")
    assert set(results(r).values()) == {"pass"}


def test_g8_handover_after_departure_or_collection_before_landing_is_flagged():
    dep, arr = int(FLIGHT["actual_dep"].timestamp()), int(FLIGHT["actual_arr"].timestamp())
    r = F.g8({"handover": dep + 600, "collection": arr - 600}, FLIGHT, ROUTE, "176-1")
    assert results(r) == {("G8", "handover"): "flag", ("G8", "collection"): "flag"}


def test_g8_impossible_flight_time_or_no_flight_is_flagged():
    short = {**FLIGHT, "actual_arr": datetime.fromtimestamp(
        int(FLIGHT["actual_dep"].timestamp()) + 3600, UTC)}
    r = F.g8({"collection": DLV}, short, ROUTE, "176-1")
    assert r[0].result == "flag" and "outside the route" in r[0].why
    assert F.g8({"collection": DLV}, None, ROUTE, "176-1")[0].result == "flag"


# --- end to end: the live tamper demo -----------------------------------------------------------

def test_forged_handover_replay_is_caught_by_g7_and_g5_and_bills_nothing(client, conn, fake):
    to_deposit_paid(client, conn, fake)
    from evidence_kit import as_user
    r = rp.replay(conn, admin(conn), "shp_demo", "forged_handover")
    assert {x["kind"] for x in r["scans"]} == {"dispatch", "handover", "collection", "delivery"}
    as_user(client, "usr_admin")
    v = client.post("/shipments/shp_demo/verify").json()
    assert v["verdict"] == "review" and state(conn) == "MANUAL_REVIEW"
    details = " ".join(f["detail"] for f in v["findings"])
    assert "G7 airline records flag" in details and "1 h 41 min before" in details
    assert "G5 photo reuse flag" in details and "near copy" in details
    assert count(conn, "adjustments") == 0                       # nothing priced, nothing billed
    stored = conn.execute("SELECT result FROM guardrail_results WHERE guardrail = 'G7'"
                          " ORDER BY id").fetchall()
    assert [g["result"] for g in stored] == ["flag", "pass"]     # handover flag, collection ok


def test_honest_replay_passes_g7_and_g8_with_a_unique_awb(client, conn, fake):
    to_deposit_paid(client, conn, fake)
    from evidence_kit import as_user
    rp.replay(conn, admin(conn), "shp_demo", "case_a")
    as_user(client, "usr_admin")
    assert client.post("/shipments/shp_demo/verify").json()["verdict"] == "pass"
    awb = conn.execute("SELECT awb_number FROM shipments").fetchone()["awb_number"]
    assert awb == rp.demo_awb("shp_demo") and awb != "176-12345675"
    rows = conn.execute("SELECT guardrail, result FROM guardrail_results WHERE guardrail IN"
                        " ('G7', 'G8')").fetchall()
    assert len(rows) == 4 and {g["result"] for g in rows} == {"pass"}
    src = {r["source"] for r in conn.execute("SELECT source FROM carrier_events")}
    assert src == {"mock_feed:demo"}                         # always labelled as mock


def test_scan_without_airline_record_goes_to_review(client, conn, fake, tmp_path):
    """No feed for the trip (e.g. the airline never reported): cannot corroborate -> review."""
    import evidence_kit as kit
    from logger_sim.device import Logger
    from test_ingest import pair, register, upload
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    kit.as_user(client, "usr_admin")
    register(client, lg)
    pair(client, lg)
    envs = kit.gen(lg, "clean")
    upload(client, lg, envs)
    from app.rules import terms as T
    kit.attach_terms(conn, T.worked_example())
    kit.record_scans(conn, envs, feed=False)
    v = client.post("/shipments/shp_demo/verify").json()
    assert v["verdict"] == "review"
    assert any("no RCS record" in f["detail"] for f in v["findings"])


# --- HANDOFF 18.2: where each attack is caught (one test each) ---------------------------------
# Gallery / last week's photo -> G4 no gallery path (scan.js) + G5:
#     test_scans.py::test_exact_photo_reuse_is_flagged, ::test_near_copy_of_an_earlier_photo_is_flagged
# Reused or 10-minute-old code -> G1: test_scans.py::test_reused_code_is_rejected,
#     ::test_code_older_than_120_seconds_is_rejected
# Handover scan without logger -> G2: test_scans.py::test_logger_must_sign_this_scans_code
# Phone clock set back a day -> G3: test_scans.py::test_server_time_is_stored_whatever_the_phone_clock_says
# Handover scanned from the packhouse -> G6: test_location_integrity.py / test_scans.py S7 tests
# Handover moved to push a warm spell onto the airline -> G7: tests above
# Perfectly flat synthetic log -> G9: test_verifier.py::test_flatline_over_3h_is_review
# Edit an audit row in the DB -> hash chain: test_audit.py


# --- review fixes ------------------------------------------------------------------------------

def test_g7_tolerance_zero_means_exact(client):
    assert F.g7({"handover": RCS + 60}, EVENTS, "COK", "DXB", 0, "176-1")[0].result == "flag"


def test_mock_airline_data_never_corroborates_a_real_shipment(conn):
    """Mock rows count only for a demo shipment in demo mode (security review, step 9)."""
    F.insert_mock_feed(conn, "176-12345675", T0, source="mock_feed:demo")
    conn.commit()
    s = conn.execute("SELECT * FROM shipments WHERE id = 'shp_demo'").fetchone()
    cps = [{"id": "chk_h", "kind": "handover", "awb_number": "176-12345675",
            "server_received_at": datetime.fromtimestamp(RCS + 300, UTC)}]
    got = {(g["guardrail"], g["result"]) for g in F.checks_for(conn, s, cps, 3600)}
    assert got == {("G7", "flag"), ("G8", "flag")}               # DEMO_MODE off in tests


def test_retried_feed_is_not_duplicated(conn):
    assert F.insert_mock_feed(conn, "176-1234567", T0) == 5
    assert F.insert_mock_feed(conn, "176-1234567", T0 + 7200) == 0


def test_connecting_flight_uses_first_departure_and_last_arrival():
    legs_flight = {**FLIGHT, "legs": 2}
    short = {**legs_flight, "actual_arr": datetime.fromtimestamp(
        int(FLIGHT["actual_dep"].timestamp()) + 3600 * 8, UTC)}      # long but via a hub
    r = F.g8({"collection": int(short["actual_arr"].timestamp()) + 600}, short, ROUTE, "176-1")
    assert r[0].result == "pass"


def test_dark_or_blank_photos_are_not_near_copies_of_each_other():
    import io
    from PIL import Image
    from app.scans import photo_hash
    def flat(v):
        out = io.BytesIO()
        Image.new("RGB", (320, 240), (v, v, v)).save(out, "JPEG")
        return out.getvalue()
    assert photo_hash.low_detail(photo_hash.dhash(flat(5)))
    assert photo_hash.low_detail(photo_hash.dhash(flat(250)))


def test_mirrored_copy_is_caught():
    import io
    from PIL import Image
    from app.scans import photo_hash
    from evidence_kit import camera_jpeg
    a = camera_jpeg()
    with Image.open(io.BytesIO(a)) as im:
        out = io.BytesIO()
        im.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(out, "JPEG", quality=80)
    m = out.getvalue()
    stored = photo_hash.dhash(a)
    assert photo_hash.distance(photo_hash.dhash(m), stored) > 6          # plain dHash misses it
    assert min(photo_hash.distance(v, stored) for v in photo_hash.variants(m)) <= 6
