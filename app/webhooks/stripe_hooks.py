"""Stripe webhooks (rule 18, HANDOFF 12.4).

1. Verify the signature over the RAW body before parsing anything.
2. Dedupe by event id (`stripe_events`, append-only): a replay is acknowledged, never re-run.
3. Never trust the event body: handlers re-fetch the object from Stripe and act on that.
4. Unknown event types are recorded as ignored and dropped.
The event row is written in the same transaction as the effect, so a crash mid-way lets
Stripe's retry run the handler again (handlers are idempotent; Stripe writes use idempotency
keys).
"""

import json
from collections.abc import Callable
from typing import Any

import psycopg
import stripe

from app.billing import finalise, money_path

HANDLED = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}
PAID = {"invoice.paid"}
RECORDED = {"quote.finalized", "quote.accepted", "invoice.finalized", "invoice.sent",
            "invoice.payment_failed", "credit_note.created", "charge.refunded",
            "checkout.session.expired", "checkout.session.async_payment_failed"}


class BadSignature(Exception):
    pass


def verify_and_parse(payload: bytes, header: str | None, secret: str) -> dict[str, Any]:
    try:
        stripe.WebhookSignature.verify_header(payload, header, secret, tolerance=300)
    except stripe.SignatureVerificationError as e:
        raise BadSignature(str(e)) from e
    return json.loads(payload)            # only after the signature checked out


def handle(conn: psycopg.Connection, event: dict[str, Any], account: str,
           client_for_shipment: Callable[[str], Any]) -> str:
    eid, etype = event.get("id"), event.get("type")
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(eid, str) or not isinstance(etype, str):
        return "ignored:malformed"
    if conn.execute("SELECT 1 FROM stripe_events WHERE event_id = %s", (eid,)).fetchone():
        return "duplicate"

    outcome = "ignored:unknown_type"
    if etype in HANDLED:
        sid = (obj.get("metadata") or {}).get("shipment_id")
        if not isinstance(sid, str) or not obj.get("id"):
            outcome = "ignored:no_shipment"
        else:
            # Body is only a hint: which session to look at. record_deposit re-fetches it.
            outcome = money_path.record_deposit(conn, client_for_shipment(sid), obj["id"],
                                                actor=f"stripe:{account}")
    elif etype in PAID:
        sid = (obj.get("metadata") or {}).get("shipment_id")
        if not isinstance(sid, str) or not obj.get("id"):
            outcome = "ignored:no_shipment"
        else:
            # Body is only a hint: record_paid re-fetches the invoice and checks it is ours.
            outcome = finalise.record_paid(conn, client_for_shipment(sid), obj["id"],
                                           actor=f"stripe:{account}")
    elif etype in RECORDED:
        outcome = "recorded"

    with conn.transaction():
        cur = conn.execute(
            "INSERT INTO stripe_events (event_id, account, type, object_id, outcome)"
            " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (eid, account, etype[:100], str(obj.get("id", ""))[:255], outcome[:100]))
        if not cur.rowcount:
            return "duplicate"
    conn.commit()
    return outcome
