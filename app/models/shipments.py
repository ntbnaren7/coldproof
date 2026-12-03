"""Shipment creation: the only way a shipment enters the state machine (state DRAFT)."""

from typing import Any

import psycopg

from app import audit
from app.ids import new_id, new_token


class InvalidShipment(ValueError):
    pass


def create_shipment(conn: psycopg.Connection, *, exporter_id: str, importer_id: str,
                    goods_value_minor: int, currency: str, actor: str,
                    lane_id: str | None = None, shipment_id: str | None = None,
                    is_demo: bool = False) -> dict[str, Any]:
    # Guard for (new) -> DRAFT: goods value + currency set, integers only (rule 4).
    if not isinstance(goods_value_minor, int) or isinstance(goods_value_minor, bool) \
            or goods_value_minor <= 0:
        raise InvalidShipment("goods_value_minor must be a positive integer (minor units)")
    if not (isinstance(currency, str) and len(currency) == 3 and currency.isalpha()):
        raise InvalidShipment("currency must be a 3-letter ISO code")
    currency = currency.lower()
    origin = dest = None
    if lane_id is not None:
        lane = conn.execute("SELECT * FROM lanes WHERE id = %s", (lane_id,)).fetchone()
        if lane is None:
            raise InvalidShipment(f"unknown lane {lane_id!r}")
        origin, dest = lane["origin_iata"], lane["dest_iata"]
    sid = shipment_id or new_id("shp")
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO shipments (id, exporter_id, importer_id, goods_value_minor, currency,"
            " lane_id, origin_iata, dest_iata, evidence_token, is_demo)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (sid, exporter_id, importer_id, goods_value_minor, currency, lane_id, origin, dest,
             new_token(), is_demo),
        ).fetchone()
        audit.append(conn, actor, "shipment.created", {
            "id": sid, "exporter_id": exporter_id, "importer_id": importer_id,
            "goods_value_minor": goods_value_minor, "currency": currency, "state": "DRAFT",
            "lane_id": lane_id, "is_demo": is_demo,
        }, shipment_id=sid)
    return row
