"""Seed reference data + demo parties. Idempotent (upserts reference data; fixed demo IDs).

    uv run python seed.py

Reference data lives in seed/reference/*.json and is traceable:
- places.json   cargo terminals + demo premises, polygons from OpenStreetMap way ids
                (regenerate with tools/osm_places.py). Unverified places are loaded but never
                used by the geofence.
- airports.json aerodrome reference points (OSM).
- routes.json   block-time windows for flight plausibility (G8); only verified routes can pass.
- airlines.json AWB prefix -> airline.
- lanes.json    trade lanes for the dashboard; payments only where payments_enabled.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from app import audit, auth, db, geo
from app.models.shipments import create_shipment

SEED_DIR = Path(__file__).resolve().parent / "seed"
REF = SEED_DIR / "reference"

EXPORTER_ID = "exp_demo"
IMPORTER_ID = "imp_demo"
DEMO_SHIPMENT_ID = "shp_demo"
DEMO_LANE = "lane_cok_dxb_seafood"
DEMO_AWB = "176-12345675"

USERS = [
    ("usr_exporter", "exporter@demo.coldproof.test", "exporter", EXPORTER_ID),
    ("usr_forwarder", "forwarder@demo.coldproof.test", "forwarder", "fwd_demo"),
    ("usr_importer", "importer@demo.coldproof.test", "importer", IMPORTER_ID),
    ("usr_admin", "admin@demo.coldproof.test", "admin", None),
]


def _load(name: str) -> list[dict]:
    return json.loads((REF / name).read_text())


def load_reference(conn: psycopg.Connection) -> None:
    for a in _load("airports.json"):
        conn.execute(
            "INSERT INTO airports (iata, name, city, country, lat_e7, lng_e7, source, source_ref)"
            " VALUES (%(iata)s, %(name)s, %(city)s, %(country)s, %(lat_e7)s, %(lng_e7)s,"
            " %(source)s, %(source_ref)s) ON CONFLICT (iata) DO UPDATE SET name = EXCLUDED.name,"
            " city = EXCLUDED.city, country = EXCLUDED.country, lat_e7 = EXCLUDED.lat_e7,"
            " lng_e7 = EXCLUDED.lng_e7, source = EXCLUDED.source, source_ref = EXCLUDED.source_ref",
            a)
    for al in _load("airlines.json"):
        conn.execute(
            "INSERT INTO airlines (awb_prefix, iata_code, name, verified) VALUES"
            " (%(awb_prefix)s, %(iata_code)s, %(name)s, %(verified)s) ON CONFLICT (awb_prefix)"
            " DO UPDATE SET iata_code = EXCLUDED.iata_code, name = EXCLUDED.name,"
            " verified = EXCLUDED.verified", al)
    for r in _load("routes.json"):
        conn.execute(
            "INSERT INTO routes (origin_iata, dest_iata, min_block_s, typical_block_s, max_block_s,"
            " operators_json, source, checked_on, verified) VALUES (%s, %s, %s, %s, %s, %s, %s, %s,"
            " %s) ON CONFLICT (origin_iata, dest_iata) DO UPDATE SET min_block_s ="
            " EXCLUDED.min_block_s, typical_block_s = EXCLUDED.typical_block_s, max_block_s ="
            " EXCLUDED.max_block_s, operators_json = EXCLUDED.operators_json, source ="
            " EXCLUDED.source, checked_on = EXCLUDED.checked_on, verified = EXCLUDED.verified",
            (r["origin"], r["dest"], r["min_block_s"], r["typical_block_s"], r["max_block_s"],
             Jsonb(r["operators"]), r["source"], r["checked_on"], r["verified"]))
    for ln in _load("lanes.json"):
        conn.execute(
            "INSERT INTO lanes (id, origin_country, origin_iata, dest_country, dest_iata, product,"
            " payments_enabled, note) VALUES (%(id)s, %(origin_country)s, %(origin_iata)s,"
            " %(dest_country)s, %(dest_iata)s, %(product)s, %(payments_enabled)s, %(note)s)"
            " ON CONFLICT (id) DO UPDATE SET payments_enabled = EXCLUDED.payments_enabled,"
            " note = EXCLUDED.note", ln)


def load_places(conn: psycopg.Connection) -> None:
    now = datetime.now(UTC)
    for p in _load("places.json"):
        limit = (geo.MAX_TERMINAL_AREA_M2 if p["kind"] == "cargo_terminal"
                 else geo.MAX_PREMISES_AREA_M2)
        errs = geo.validate_polygon(p["polygon_geojson"], limit)
        if errs:
            raise ValueError(f"place {p['id']} has an invalid polygon: {errs}")
        verified_at = now if p["verified"] else None
        verified_by = f"desk-review:{p['source']}" if p["verified"] else None
        conn.execute(
            "INSERT INTO places (id, kind, name, polygon_geojson, airport_iata, org_id, direction,"
            " airline_prefixes, buffer_m, source, source_ref, verified_at, verified_by, notes)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, polygon_geojson ="
            " EXCLUDED.polygon_geojson, airline_prefixes = EXCLUDED.airline_prefixes, buffer_m ="
            " EXCLUDED.buffer_m, source_ref = EXCLUDED.source_ref, notes = EXCLUDED.notes,"
            " verified_at = CASE WHEN EXCLUDED.verified_at IS NULL THEN NULL"
            "   ELSE COALESCE(places.verified_at, EXCLUDED.verified_at) END,"
            " verified_by = CASE WHEN EXCLUDED.verified_at IS NULL THEN NULL"
            "   ELSE COALESCE(places.verified_by, EXCLUDED.verified_by) END",
            (p["id"], p["kind"], p["name"], Jsonb(p["polygon_geojson"]), p.get("airport_iata"),
             p.get("org_id"), p.get("direction"), p.get("airline_prefixes"), p["buffer_m"],
             p["source"], p["source_ref"], verified_at, verified_by, p["notes"]))


def _store_exporter_key(conn: psycopg.Connection) -> None:
    """Encrypt the exporter's Stripe key from the environment into the DB (rule 17).
    Skipped quietly when no key is configured (tests, fresh clones)."""
    import os

    from app.billing import stripe_client
    key = os.environ.get("EXPORTER_STRIPE_RESTRICTED_KEY", "")
    if not key:
        return
    try:
        stripe_client.store_exporter_key(conn, EXPORTER_ID, key)
    except stripe_client.StripeConfigError as e:
        print(f"seed: exporter Stripe key not stored: {e}")


def run(conn: psycopg.Connection) -> None:
    with conn.transaction():
        load_reference(conn)
        conn.execute(
            "INSERT INTO exporters (id, name, country, city) VALUES (%s, %s, 'IN', 'Kochi')"
            " ON CONFLICT DO NOTHING", (EXPORTER_ID, "Kayal Coast Seafoods (demo)"))
        # Fictional importer at the unnamed Al Quoz plot used for the demo cold store. A billing
        # + shipping address outside India is required for export payments (Stripe India).
        conn.execute(
            "INSERT INTO importers (id, exporter_id, name, email, country, city, address_line1)"
            " VALUES (%s, %s, %s, %s, 'AE', 'Dubai', %s) ON CONFLICT (id) DO UPDATE"
            " SET address_line1 = COALESCE(importers.address_line1, EXCLUDED.address_line1)",
            (IMPORTER_ID, EXPORTER_ID, "Creekside Fresh Trading (demo)",
             "importer@demo.coldproof.test", "Al Quoz Industrial Area 3"))
        _store_exporter_key(conn)
        demo_pw = os.environ.get("DEMO_USER_PASSWORD", "")
        for uid, email, party, org in USERS:
            conn.execute(
                "INSERT INTO users (id, email, party, org_id) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING", (uid, email, party, org))
            if demo_pw:     # demo sign-in; no password set = the account cannot sign in
                conn.execute("UPDATE users SET password_hash = %s WHERE id = %s"
                             " AND password_hash IS NULL", (auth.hash_password(demo_pw), uid))
        load_places(conn)
        for ev in json.loads((SEED_DIR / "carrier_events.json").read_text()):
            conn.execute(
                "INSERT INTO carrier_events (awb_number, status_code, station, event_at, source)"
                " VALUES (%s, %s, %s, %s, 'mock_feed') ON CONFLICT DO NOTHING",
                (ev["awb"], ev["code"], ev["station"], ev["at"]))
        for f in json.loads((SEED_DIR / "flights.json").read_text()):
            conn.execute(
                "INSERT INTO flights (awb_number, flight_no, sched_dep, sched_arr, actual_dep,"
                " actual_arr) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (f["awb"], f["flight_no"], f["sched_dep"], f["sched_arr"],
                 f["actual_dep"], f["actual_arr"]))
        exists = conn.execute("SELECT 1 FROM shipments WHERE id = %s",
                              (DEMO_SHIPMENT_ID,)).fetchone()
        if not exists:
            # Worked example from HANDOFF 10.3: $8,000 goods.
            create_shipment(conn, exporter_id=EXPORTER_ID, importer_id=IMPORTER_ID,
                            goods_value_minor=800000, currency="usd", actor="seed",
                            lane_id=DEMO_LANE, shipment_id=DEMO_SHIPMENT_ID,
                            is_demo=True)
            audit.append(conn, "seed", "seed.loaded", {"awb": DEMO_AWB})
        conn.execute("UPDATE shipments SET forwarder_id = 'fwd_demo' WHERE id = %s"
                     " AND forwarder_id IS NULL", (DEMO_SHIPMENT_ID,))


if __name__ == "__main__":
    with db.connect() as c:
        run(c)
        c.commit()
        n = {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]
             for t in ("airports", "lanes", "routes", "places", "carrier_events")}
        v = c.execute("SELECT count(*) AS n FROM places WHERE verified_at IS NOT NULL").fetchone()
    print("seeded:", ", ".join(f"{k}={x}" for k, x in n.items()),
          f"(verified places={v['n']}), demo shipment {DEMO_SHIPMENT_ID} on {DEMO_LANE}")
