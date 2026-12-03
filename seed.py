"""Seed demo data. Idempotent: fixed IDs, ON CONFLICT DO NOTHING.

    uv run python seed.py

Place polygons are APPROXIMATE rectangles picked from memory of the map — verify each one on
a real map before relying on the geofence (G6, step 8).
"""

import json
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from app import audit, db
from app.models.shipments import create_shipment

SEED_DIR = Path(__file__).resolve().parent / "seed"

EXPORTER_ID = "exp_demo"
IMPORTER_ID = "imp_demo"
DEMO_SHIPMENT_ID = "shp_demo"
DEMO_AWB = "176-12345675"

USERS = [
    ("usr_exporter", "exporter@demo.coldproof.test", "exporter", EXPORTER_ID),
    ("usr_forwarder", "forwarder@demo.coldproof.test", "forwarder", "fwd_demo"),
    ("usr_importer", "importer@demo.coldproof.test", "importer", IMPORTER_ID),
    ("usr_admin", "admin@demo.coldproof.test", "admin", None),
]


def _rect(lat: float, lng: float, half_deg: float) -> dict:
    """Closed GeoJSON polygon ([lng, lat] order) around a centre point."""
    s, n, w, e = lat - half_deg, lat + half_deg, lng - half_deg, lng + half_deg
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


# (id, kind, name, centre lat, centre lng, half-size in degrees; 0.005 deg ~ 550 m)
PLACES = [
    ("plc_packhouse", "packhouse", "Packhouse, Aroor seafood cluster (approx.)", 9.8700, 76.3040, 0.004),
    ("plc_cok_cargo", "origin_terminal", "COK airport cargo terminal (approx.)", 10.1520, 76.3950, 0.008),
    ("plc_dxb_cargo", "destination_terminal", "DXB Dubai Cargo Village (approx.)", 25.2600, 55.3620, 0.008),
    ("plc_importer_store", "importer_store", "Importer cold store, Al Quoz (approx.)", 25.1330, 55.2350, 0.004),
]


def run(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute(
            "INSERT INTO exporters (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (EXPORTER_ID, "Kayal Coast Seafoods (demo)"),
        )
        conn.execute(
            "INSERT INTO importers (id, exporter_id, name, email, country)"
            " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (IMPORTER_ID, EXPORTER_ID, "Creekside Fresh Trading (demo)",
             "importer@demo.coldproof.test", "AE"),
        )
        for uid, email, party, org in USERS:
            conn.execute(
                "INSERT INTO users (id, email, party, org_id) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING", (uid, email, party, org),
            )
        for pid, kind, name, lat, lng, half in PLACES:
            conn.execute(
                "INSERT INTO places (id, kind, name, polygon_geojson) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING", (pid, kind, name, Jsonb(_rect(lat, lng, half))),
            )
        for ev in json.loads((SEED_DIR / "carrier_events.json").read_text()):
            conn.execute(
                "INSERT INTO carrier_events (awb_number, status_code, station, event_at, source)"
                " VALUES (%s, %s, %s, %s, 'mock_feed') ON CONFLICT DO NOTHING",
                (ev["awb"], ev["code"], ev["station"], ev["at"]),
            )
        for f in json.loads((SEED_DIR / "flights.json").read_text()):
            conn.execute(
                "INSERT INTO flights (awb_number, flight_no, sched_dep, sched_arr, actual_dep,"
                " actual_arr) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (f["awb"], f["flight_no"], f["sched_dep"], f["sched_arr"],
                 f["actual_dep"], f["actual_arr"]),
            )
        exists = conn.execute("SELECT 1 FROM shipments WHERE id = %s",
                              (DEMO_SHIPMENT_ID,)).fetchone()
        if not exists:
            # Worked example from HANDOFF 10.3: $8,000 goods.
            create_shipment(conn, exporter_id=EXPORTER_ID, importer_id=IMPORTER_ID,
                            goods_value_minor=800000, currency="usd", actor="seed",
                            shipment_id=DEMO_SHIPMENT_ID)
            audit.append(conn, "seed", "seed.loaded", {"awb": DEMO_AWB})


if __name__ == "__main__":
    with db.connect() as c:
        run(c)
        c.commit()
    print("seeded: exporter, importer, 4 users, 4 places, carrier events + flight for",
          DEMO_AWB, "and draft shipment", DEMO_SHIPMENT_ID)
