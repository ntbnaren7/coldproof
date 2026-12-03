"""Rebuild seed/reference/places.json from OpenStreetMap way ids (reproducible, traceable).

    uv run python tools/osm_places.py            # fetch every way in PLACES, write places.json

Each place lists the OSM way ids whose footprints make up the terminal; the polygon stored in the
seed file is exactly those footprints (MultiPolygon if more than one). The geofence adds
`buffer_m` around the footprint at check time; we never widen or invent geometry here.
Data (c) OpenStreetMap contributors, ODbL.
"""

import json
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "seed" / "reference" / "places.json"
API = "https://api.openstreetmap.org/api/0.6/way/{}/full.json"

# id, airport, direction, airline AWB prefixes (None = all), buffer_m, verified, ways, notes
PLACES = [
    {
        "id": "plc_cok_cargo", "name": "COK Cochin International Airport — Cargo Terminal",
        "airport_iata": "COK", "direction": "both", "airline_prefixes": None, "buffer_m": 250,
        "verified": True, "ways": [254094568],
        "notes": "OSM 'Cargo Terminal' (aeroway=terminal). CIAL runs one export cargo terminal for "
                 "all airlines (expanded Dec 2025); the expansion's exact footprint is not in OSM, "
                 "so 250 m buffer covers the cargo-side yard. Confirm on first live handover scan.",
    },
    {
        "id": "plc_dxb_ek_skycargo", "name": "DXB Emirates SkyCargo terminal",
        "airport_iata": "DXB", "direction": "both", "airline_prefixes": ["176"], "buffer_m": 300,
        "verified": True, "ways": [249217154, 437547162],
        "notes": "Two OSM buildings named 'Emirates SkyCargo'. Emirates belly cargo (AWB 176) is "
                 "handled here; freighter cargo may route via DWC (not mapped in OSM -> flag).",
    },
    {
        "id": "plc_dxb_dnata_freightgate", "name": "DXB dnata FreightGate, Dubai Cargo Village",
        "airport_iata": "DXB", "direction": "import", "airline_prefixes": None, "buffer_m": 300,
        "verified": False, "ways": [117084859],
        "notes": "UNVERIFIED: dnata FreightGate is a forwarder warehouse complex; we have not "
                 "confirmed which DXB terminal releases non-Emirates import cargo. Not used by the "
                 "geofence until verified (scans for these airlines are flagged).",
    },
    {
        "id": "plc_blr_cargo_district", "name": "BLR Kempegowda Airport — Cargo District",
        "airport_iata": "BLR", "direction": "both", "airline_prefixes": None, "buffer_m": 150,
        "verified": True, "ways": [1364065700],
        "notes": "OSM landuse=industrial 'Cargo District' (0.57 km2) containing the Menzies Bobba "
                 "and other cargo terminals; footprint already includes the yards.",
    },
    {
        "id": "plc_bom_cargo", "name": "BOM Mumbai Airport — Sahar cargo terminals",
        "airport_iata": "BOM", "direction": "both", "airline_prefixes": None, "buffer_m": 250,
        "verified": True, "ways": [1126354791, 1126354796],
        "notes": "Two OSM warehouses named 'Cargo Terminal' on the Sahar side of BOM.",
    },
    {
        "id": "plc_ams_klm_cargo", "name": "AMS Schiphol — KLM Cargo buildings I-III",
        "airport_iata": "AMS", "direction": "both", "airline_prefixes": ["074"], "buffer_m": 200,
        "verified": True, "ways": [413362188, 268641366, 268641358],
        "notes": "OSM 'Cargo Building I/II/III' (operator KLM Cargo). KLM-handled AWBs only.",
    },
    {
        "id": "plc_lhr_iag_cargo", "name": "LHR Heathrow — IAG Cargo",
        "airport_iata": "LHR", "direction": "both", "airline_prefixes": ["125"], "buffer_m": 150,
        "verified": True, "ways": [980871358],
        "notes": "OSM landuse=industrial 'IAG Cargo' (British Airways AWB 125).",
    },
    # Demo premises for the FICTIONAL seed companies: small unnamed industrial plots, so no real
    # business is implied. Real customers register premises on site (scan flow, step 7).
    {
        "id": "plc_demo_packhouse", "kind": "packhouse", "org_id": "exp_demo",
        "name": "Demo packhouse, Aroor industrial plot (fictional company)",
        "buffer_m": 75, "verified": True, "ways": [619390896],
        "notes": "Unnamed OSM landuse=industrial plot in the Aroor seafood-processing area.",
    },
    {
        "id": "plc_demo_cold_store", "kind": "importer_store", "org_id": "imp_demo",
        "name": "Demo cold store, Al Quoz industrial plot (fictional company)",
        "buffer_m": 75, "verified": True, "ways": [498583487],
        "notes": "Unnamed OSM landuse=industrial plot in Al Quoz, Dubai.",
    },
]


def fetch_way(way_id: int) -> list[list[float]]:
    req = urllib.request.Request(API.format(way_id), headers={"User-Agent": "coldproof-seed/0.1"})
    data = json.loads(urllib.request.urlopen(req, timeout=60).read())
    nodes = {e["id"]: (e["lon"], e["lat"]) for e in data["elements"] if e["type"] == "node"}
    way = next(e for e in data["elements"] if e["type"] == "way" and e["id"] == way_id)
    ring = [[round(nodes[n][0], 7), round(nodes[n][1], 7)] for n in way["nodes"]]
    if ring[0] != ring[-1]:
        raise SystemExit(f"way {way_id} is not closed")
    return ring


def main() -> None:
    out = []
    for p in PLACES:
        rings = []
        for w in p["ways"]:
            rings.append(fetch_way(w))
            time.sleep(1)  # be polite to the OSM API
        geom = ({"type": "Polygon", "coordinates": [rings[0]]} if len(rings) == 1
                else {"type": "MultiPolygon", "coordinates": [[r] for r in rings]})
        out.append({
            "id": p["id"], "kind": p.get("kind", "cargo_terminal"), "name": p["name"],
            "org_id": p.get("org_id"), "airport_iata": p.get("airport_iata"),
            "direction": p.get("direction"), "airline_prefixes": p.get("airline_prefixes"),
            "buffer_m": p["buffer_m"],
            "verified": p["verified"], "source": "osm",
            "source_ref": ",".join(f"way/{w}" for w in p["ways"]),
            "fetched_on": date.today().isoformat(), "notes": p["notes"],
            "polygon_geojson": geom,
        })
        print("fetched", p["id"], p["ways"], file=sys.stderr)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print("wrote", OUT, file=sys.stderr)


if __name__ == "__main__":
    main()
