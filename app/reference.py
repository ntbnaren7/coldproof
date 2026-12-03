"""Which verified places a scan is expected at, given the shipment's lane and AWB airline."""

from typing import Any

import psycopg

from app import awb as awb_mod
from app import geo

PLACE_FOR_SCAN = {
    "dispatch": "packhouse",
    "handover": "cargo_terminal",
    "collection": "cargo_terminal",
    "delivery": "importer_store",
}


def expected_places(conn: psycopg.Connection, shipment: dict[str, Any], kind: str,
                    awb: str | None = None) -> list[dict[str, Any]]:
    """Verified places where a `kind` scan for this shipment may happen. Empty list = flag."""
    if kind == "dispatch":
        return conn.execute(
            "SELECT * FROM places WHERE kind = 'packhouse' AND org_id = %s"
            " AND verified_at IS NOT NULL", (shipment["exporter_id"],)).fetchall()
    if kind == "delivery":
        return conn.execute(
            "SELECT * FROM places WHERE kind = 'importer_store' AND org_id = %s"
            " AND verified_at IS NOT NULL", (shipment["importer_id"],)).fetchall()
    if kind in ("handover", "collection"):
        airport = shipment["origin_iata"] if kind == "handover" else shipment["dest_iata"]
        direction = "export" if kind == "handover" else "import"
        awb = awb or shipment.get("awb_number")
        if not airport or not awb:
            return []
        try:
            prefix = awb_mod.prefix_of(awb)
        except awb_mod.InvalidAWB:
            return []
        return conn.execute(
            "SELECT * FROM places WHERE kind = 'cargo_terminal' AND airport_iata = %s"
            " AND direction IN (%s, 'both') AND verified_at IS NOT NULL"
            " AND (airline_prefixes IS NULL OR %s = ANY(airline_prefixes))",
            (airport, direction, prefix)).fetchall()
    raise ValueError(f"unknown scan kind {kind!r}")


def geofence_scan(conn: psycopg.Connection, shipment: dict[str, Any], kind: str,
                  lat_e7: int | None, lng_e7: int | None, accuracy_m: int | None,
                  awb: str | None = None) -> geo.GeofenceResult:
    return geo.check(lat_e7, lng_e7, accuracy_m, expected_places(conn, shipment, kind, awb))
