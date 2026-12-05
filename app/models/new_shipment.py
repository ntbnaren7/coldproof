"""Start a new shipment from places, companies and lanes that are already registered.

A shipment may start only where every scan has an approved place to land on: the exporter's
packhouse (dispatch), the origin airport's cargo terminal (handover), the destination
airport's cargo terminal (collection) and the importer's cold store (delivery). New places,
companies and lanes are onboarding, done outside this form, so a scan can never be checked
against a location someone typed in on the spot.

`options` lists every lane x exporter x importer the user may start, with the reasons any of
them is not ready; `start` re-checks the chosen one on the server and creates the shipment.
"""

from typing import Any

from app.config import settings
from app.models.shipments import create_shipment

CURRENCY = "usd"                       # one currency until the money path is checked for others
MAX_GOODS_MINOR = 100_000_000          # USD 1,000,000 per shipment


class NewShipmentError(ValueError):
    pass


def _verified(conn, sql: str, args: tuple) -> bool:
    return conn.execute(f"SELECT 1 FROM places WHERE verified_at IS NOT NULL AND {sql} LIMIT 1",
                        args).fetchone() is not None


def _problems(conn, lane: dict, exp: dict, imp: dict) -> list[str]:
    why = []
    if not lane["payments_enabled"]:
        why.append("payments are not switched on for this lane")
    if lane["origin_country"] != exp["country"]:
        why.append(f"{exp['name']} does not ship from {lane['origin_country']}")
    if lane["dest_country"] != imp["country"]:
        why.append(f"{imp['name']} is not in {lane['dest_country']}")
    if not _verified(conn, "kind = 'packhouse' AND org_id = %s", (exp["id"],)):
        why.append(f"no approved packhouse for {exp['name']}")
    if not _verified(conn, "kind = 'cargo_terminal' AND airport_iata = %s"
                     " AND direction IN ('export', 'both')", (lane["origin_iata"],)):
        why.append(f"no approved export cargo terminal at {lane['origin_iata']}")
    if not _verified(conn, "kind = 'cargo_terminal' AND airport_iata = %s"
                     " AND direction IN ('import', 'both')", (lane["dest_iata"],)):
        why.append(f"no approved import cargo terminal at {lane['dest_iata']}")
    if not _verified(conn, "kind = 'importer_store' AND org_id = %s", (imp["id"],)):
        why.append(f"no approved cold store for {imp['name']}")
    if not exp["stripe_restricted_key_enc"]:
        why.append(f"{exp['name']} has no Stripe account connected")
    return why


def options(conn, user: dict) -> list[dict[str, Any]]:
    """Every lane x exporter x importer this user may start, ready ones first."""
    if user["party"] == "exporter":
        exporters = conn.execute("SELECT * FROM exporters WHERE id = %s", (user["org_id"],))
    elif user["party"] == "admin":
        exporters = conn.execute("SELECT * FROM exporters ORDER BY name")
    else:
        return []
    lanes = conn.execute("SELECT * FROM lanes ORDER BY origin_iata, dest_iata, id").fetchall()
    out = []
    for exp in exporters.fetchall():
        for imp in conn.execute("SELECT * FROM importers WHERE exporter_id = %s ORDER BY name",
                                (exp["id"],)).fetchall():
            for lane in lanes:
                why = _problems(conn, lane, exp, imp)
                out.append({"key": f"{lane['id']}|{exp['id']}|{imp['id']}", "lane": lane,
                            "exporter": exp, "importer": imp, "ready": not why, "why": why})
    return sorted(out, key=lambda o: not o["ready"])


def start(conn, user: dict, key: str, goods_value_minor: int) -> dict:
    """Create the shipment in DRAFT after re-checking the choice on the server."""
    choice = next((o for o in options(conn, user) if o["key"] == key), None)
    if choice is None:
        raise NewShipmentError("choose a lane, exporter and importer from the list")
    if not choice["ready"]:
        raise NewShipmentError("this combination is not ready: " + "; ".join(choice["why"]))
    if not 0 < goods_value_minor <= MAX_GOODS_MINOR:
        raise NewShipmentError("goods value must be between USD 0.01 and USD 1,000,000")
    exp, imp, lane = choice["exporter"], choice["importer"], choice["lane"]
    fwd = conn.execute("SELECT forwarder_id FROM shipments WHERE exporter_id = %s AND"
                       " importer_id = %s AND forwarder_id IS NOT NULL ORDER BY created_at DESC"
                       " LIMIT 1", (exp["id"], imp["id"])).fetchone()
    row = create_shipment(conn, exporter_id=exp["id"], importer_id=imp["id"],
                          goods_value_minor=goods_value_minor, currency=CURRENCY,
                          actor=f"user:{user['id']}", lane_id=lane["id"],
                          is_demo=settings.demo_mode)
    if fwd:
        conn.execute("UPDATE shipments SET forwarder_id = %s WHERE id = %s",
                     (fwd["forwarder_id"], row["id"]))
    conn.commit()
    return row
