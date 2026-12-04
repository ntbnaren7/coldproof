"""Our own usage billing on the platform account (sandbox B, HANDOFF 12.3).

One meter event per settled shipment (`shipments_settled`) and per sent claim pack
(`claim_packs_sent`). The `meter_events` row is written in the SAME transaction as the state
change, so the fact "this is billable" can never be lost; sending to Stripe happens after commit
and carries the row's identifier (Stripe dedupes meter events by identifier), so a retry never
bills twice. A send failure is recorded on the row and retried later; it never blocks settlement.

`setup()` creates, once, the meters, metered prices, the exporter as our customer and a
subscription, all tagged metadata.coldproof_role = platform.
"""

from typing import Any

import psycopg

from app.billing.stripe_client import idem
from app.canonical import canonical_hash

ROLE = {"coldproof_role": "platform"}
METERS = {
    "shipments_settled": ("Shipments settled", 2500),     # $25.00 per settled shipment (est.)
    "claim_packs_sent": ("Claim packs sent", 1000),        # $10.00 per claim pack (est.)
}


def _md(obj) -> dict:
    m = getattr(obj, "metadata", None) or {}
    return m.to_dict() if hasattr(m, "to_dict") else dict(m)


def send_pending(conn: psycopg.Connection, client: Any, limit: int = 50) -> list[tuple[str, str]]:
    rows = conn.execute("SELECT m.*, e.platform_customer_id FROM meter_events m JOIN exporters e"
                        " ON e.id = m.exporter_id WHERE m.sent_at IS NULL ORDER BY m.created_at"
                        " LIMIT %s", (limit,)).fetchall()
    out = []
    for r in rows:
        if not r["platform_customer_id"]:
            conn.execute("UPDATE meter_events SET last_error = %s WHERE identifier = %s",
                         ("exporter has no platform customer (run platform setup)",
                          r["identifier"]))
            conn.commit()
            out.append((r["identifier"], "error:no_platform_customer"))
            continue
        try:
            client.v1.billing.meter_events.create(params={
                "event_name": r["meter"], "identifier": r["identifier"],
                "timestamp": int(r["created_at"].timestamp()),
                "payload": {"stripe_customer_id": r["platform_customer_id"], "value": "1"},
            })
        except Exception as e:  # noqa: BLE001 - recorded on the row, retried later
            conn.execute("UPDATE meter_events SET last_error = %s WHERE identifier = %s",
                         (f"{type(e).__name__}: {e}"[:300], r["identifier"]))
            conn.commit()
            out.append((r["identifier"], "error"))
            continue
        conn.execute("UPDATE meter_events SET sent_at = now(), last_error = NULL"
                     " WHERE identifier = %s AND sent_at IS NULL", (r["identifier"],))
        conn.commit()
        out.append((r["identifier"], "sent"))
    return out


def setup(conn: psycopg.Connection, client: Any) -> dict[str, Any]:
    """Idempotent: finds existing objects by event name / metadata before creating any."""
    meters = {m.event_name: m for m in client.v1.billing.meters.list(
        params={"limit": 100}).data if m.status == "active"}
    prices: dict[str, str] = {}
    for event, (name, unit) in METERS.items():
        meter = meters.get(event) or client.v1.billing.meters.create(params={
            "display_name": name, "event_name": event,
            "default_aggregation": {"formula": "count"},
            "customer_mapping": {"type": "by_id", "event_payload_key": "stripe_customer_id"},
            "value_settings": {"event_payload_key": "value"},
        }, options=idem("platform", f"meter_{event}"))
        found = [p for p in client.v1.prices.list(params={"limit": 100, "active": True}).data
                 if _md(p).get("meter_event") == event and _md(p).get("coldproof_role")
                 == "platform"]
        price = found[0] if found else client.v1.prices.create(params={
            "currency": "usd", "unit_amount": unit,
            "recurring": {"interval": "month", "usage_type": "metered", "meter": meter.id},
            "product_data": {"name": f"ColdProof - {name.lower()}"},
            "metadata": {**ROLE, "meter_event": event},
        }, options=idem("platform", f"price_{event}"))
        prices[event] = price.id
    done = []
    for exp in conn.execute("SELECT * FROM exporters ORDER BY id").fetchall():
        cus_id = exp["platform_customer_id"]
        u = conn.execute("SELECT email FROM users WHERE party = 'exporter' AND org_id = %s"
                         " ORDER BY id LIMIT 1", (exp["id"],)).fetchone()
        if u is None:
            continue                    # no one to send our monthly invoice to
        if not cus_id:
            cus = client.v1.customers.create(params={
                "name": exp["name"], "email": u["email"],
                "metadata": {**ROLE, "exporter_id": exp["id"]}},
                options=idem(f"exporter:{exp['id']}", "platform_customer_v2"))
            cus_id = cus.id
            conn.execute("UPDATE exporters SET platform_customer_id = %s WHERE id = %s",
                         (cus_id, exp["id"]))
            conn.commit()
        elif not client.v1.customers.retrieve(cus_id).email:
            client.v1.customers.update(cus_id, params={"email": u["email"]})
        subs = client.v1.subscriptions.list(params={"customer": cus_id, "limit": 10}).data
        if not any(s.status in ("active", "trialing") for s in subs):
            params = {
                # Charged automatically at month end (the exporter adds a card in our billing
                # portal); the first metered invoice is $0, so no card is needed to start.
                "customer": cus_id, "collection_method": "charge_automatically",
                "items": [{"price": p} for p in prices.values()],
                "metadata": {**ROLE, "exporter_id": exp["id"]},
            }
            client.v1.subscriptions.create(params=params, options=idem(
                f"exporter:{exp['id']}", "platform_subscription", canonical_hash(params)[:12]))
        done.append(exp["id"])
    return {"prices": prices, "exporters": done}


def bill(conn: psycopg.Connection, client: Any, exporter_id: str) -> dict[str, Any]:
    """The exporter's running ColdProof bill for this period.

    Stripe's own preview of the next subscription invoice is the source of truth for money;
    our meter_events rows are shown next to it, so anyone can reconcile "what ColdProof
    recorded as billable" with "what Stripe will charge". Stripe being unreachable never
    hides the recorded events."""
    events = conn.execute(
        "SELECT m.*, s.archived_at FROM meter_events m JOIN shipments s ON s.id = m.shipment_id"
        " WHERE m.exporter_id = %s ORDER BY m.created_at DESC LIMIT 200",
        (exporter_id,)).fetchall()
    counts = {k: sum(e["meter"] == k for e in events) for k in METERS}
    out: dict[str, Any] = {"events": events, "counts": counts, "stripe": None, "error": None,
                           "unsent": sum(e["sent_at"] is None for e in events),
                           "units": {k: v[1] for k, v in METERS.items()},
                           "names": {k: v[0] for k, v in METERS.items()}}
    ex = conn.execute("SELECT platform_customer_id FROM exporters WHERE id = %s",
                      (exporter_id,)).fetchone()
    if client is None:
        out["error"] = "Stripe is not configured for ColdProof's own billing"
        return out
    if not ex or not ex["platform_customer_id"]:
        out["error"] = "not yet set up as a ColdProof customer in Stripe"
        return out
    try:
        subs = [x for x in client.v1.subscriptions.list(params={
            "customer": ex["platform_customer_id"], "limit": 10}).data
            if x.status in ("active", "trialing")]
        if not subs:
            out["error"] = "no active ColdProof subscription"
            return out
        p = client.v1.invoices.create_preview(params={
            "customer": ex["platform_customer_id"], "subscription": subs[0].id})
        by_price = {pr.id: _md(pr).get("meter_event") for pr in client.v1.prices.list(
            params={"limit": 100}).data if _md(pr).get("coldproof_role") == "platform"}
        stripe_counts: dict[str, int] = {}
        lines = []
        for li in p.lines.data:
            meter = by_price.get(_line_price(li)) or next(
                (k for k, (name, _) in METERS.items()
                 if name.lower() in (li.description or "").lower()), None)
            if meter:
                stripe_counts[meter] = stripe_counts.get(meter, 0) + (li.quantity or 0)
            lines.append({"description": li.description, "quantity": li.quantity or 0,
                          "amount": li.amount, "meter": meter})
        # Compare like with like: Stripe's preview covers this period and events it received.
        period = {k: 0 for k in METERS}
        for r in conn.execute(
                "SELECT meter, count(*) AS n FROM meter_events WHERE exporter_id = %s AND"
                " sent_at IS NOT NULL AND created_at >= to_timestamp(%s) GROUP BY meter",
                (exporter_id, p.period_start)):
            period[r["meter"]] = r["n"]
        out["stripe"] = {"total": p.total, "currency": p.currency, "lines": lines,
                         "period_start": p.period_start, "period_end": p.period_end,
                         "counts": stripe_counts, "ours": period}
    except Exception as e:                 # Stripe down or misconfigured: show what we recorded
        out["error"] = f"Stripe preview unavailable ({type(e).__name__})"
    return out


def _line_price(li) -> str | None:
    """The price id on an invoice line, across API shapes (pricing.price_details or price)."""
    pd = getattr(getattr(li, "pricing", None), "price_details", None)
    if pd is not None and getattr(pd, "price", None):
        return pd.price
    pr = getattr(li, "price", None)
    return getattr(pr, "id", None) if pr is not None else None


def usage(conn: psycopg.Connection, exporter_id: str) -> list[dict]:
    return conn.execute("SELECT * FROM meter_events WHERE exporter_id = %s ORDER BY created_at"
                        " DESC LIMIT 50", (exporter_id,)).fetchall()


if __name__ == "__main__":                 # uv run python -m app.billing.platform
    from dotenv import load_dotenv
    load_dotenv()
    from app import db
    from app.billing.stripe_client import platform_client
    with db.connect() as c:
        print(setup(c, platform_client()))
