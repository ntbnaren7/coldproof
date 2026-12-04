"""Money path on the exporter's Stripe account (HANDOFF 12.2, 12.4, 13.1).

typed terms -> canonical hash -> Stripe quote (finalised) -> importer accepts the exact hash ->
Stripe quote accepted -> draft invoice (auto_advance=false) -> Checkout deposit (3DS) ->
webhook (verify, dedupe, re-fetch) -> negative "less deposit paid" line -> DEPOSIT_PAID.

Rules kept here:
  * money in integer minor units; the deposit amount comes from one function (terms.deposit_minor)
  * every Stripe write carries a deterministic idempotency key and metadata.shipment_id
  * never trust a webhook body: re-fetch the object; act only when the re-fetched state says so
  * India export rules: buyer name, billing + shipping address outside India, and a description
    of the goods on every charge (else Stripe declines it); refused here before calling Stripe
  * the deposit is exporter revenue, never "held" (rule 1)
"""

import os
import re
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app import audit
from app.billing.stripe_client import idem
from app.canonical import canonical, canonical_hash
from app.ids import new_id
from app.rules import terms as terms_mod
from app.state_machine import TransitionError, shipment_machine

ROLE = {"coldproof_role": "exporter"}
DAYS_UNTIL_DUE = 7


class MoneyPathError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _shipment(conn, sid: str, *, lock: bool = False) -> dict:
    s = conn.execute("SELECT * FROM shipments WHERE id = %s" + (" FOR UPDATE" if lock else ""),
                     (sid,)).fetchone()
    if s is None:
        raise MoneyPathError(404, "shipment not found")
    return s


def fire(conn, sid: str, trigger: str, actor: str, ctx: dict) -> None:
    """State change; a concurrent request that already moved the shipment gets a clean 409."""
    try:
        shipment_machine.fire(conn, sid, trigger, actor, ctx)
    except TransitionError as e:
        raise MoneyPathError(409, f"already done or not allowed now ({e})") from e


def _require_org(conn, user_id: str, s: dict, party: str) -> None:
    """The acting user must be this shipment's exporter / importer (rule 19, G13)."""
    u = conn.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
    org = s["exporter_id"] if party == "exporter" else s["importer_id"]
    if u is None or u["party"] != party or u["org_id"] != org:
        raise MoneyPathError(403, f"only the shipment's {party} can do this")


def _need_state(s: dict, *states: str) -> None:
    if s["state"] not in states:
        raise MoneyPathError(409, f"not allowed in state {s['state']}")


def _refs(conn, sid: str) -> dict:
    conn.execute("INSERT INTO stripe_refs (shipment_id) VALUES (%s) ON CONFLICT DO NOTHING",
                 (sid,))
    return conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s", (sid,)).fetchone()


def _set_refs(conn, sid: str, **cols: Any) -> None:
    sets = ", ".join(f"{k} = %s" for k in cols)
    conn.execute(f"UPDATE stripe_refs SET {sets}, updated_at = now() WHERE shipment_id = %s",
                 (*cols.values(), sid))


def _terms(conn, s: dict) -> dict:
    if not s["terms_id"]:
        raise MoneyPathError(409, "no frozen terms")
    t = conn.execute("SELECT * FROM terms WHERE id = %s", (s["terms_id"],)).fetchone()
    if canonical_hash(t["body_json"]) != t["canonical_hash"]:
        raise MoneyPathError(409, "stored terms no longer match their hash")
    return t


def base_url() -> str:
    """Public base URL for Stripe redirect links and the invoice footer."""
    url = os.environ.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?", url):
        raise MoneyPathError(503, "APP_BASE_URL must be a plain http(s) origin (set the tunnel URL)")
    return url


# --- India export details -------------------------------------------------------------------

@dataclass(frozen=True)
class ExportDetails:
    name: str
    email: str
    address: dict[str, str]
    description: str

    def stripe_address(self) -> dict[str, str]:
        return {k: v for k, v in self.address.items() if v}


def _payments_enabled(conn, s: dict) -> None:
    lane = conn.execute("SELECT payments_enabled FROM lanes WHERE id = %s",
                        (s["lane_id"],)).fetchone() if s["lane_id"] else None
    if not lane or not lane["payments_enabled"]:
        raise MoneyPathError(409, "payments are not enabled on this lane (evidence only)")


def export_details(conn, s: dict) -> ExportDetails:
    """Buyer + goods details Stripe requires for an export charge from an Indian account.
    Missing or Indian address -> refused before any Stripe call (a declined charge later is
    worse than a clear message now)."""
    imp = conn.execute("SELECT * FROM importers WHERE id = %s", (s["importer_id"],)).fetchone()
    exp = conn.execute("SELECT * FROM exporters WHERE id = %s", (s["exporter_id"],)).fetchone()
    missing = [f for f in ("name", "email", "address_line1", "city", "country") if not imp[f]]
    if missing:
        raise MoneyPathError(409, f"importer is missing {', '.join(missing)} "
                             "(required for export payments)")
    if imp["country"] == "IN" or imp["country"] == exp["country"]:
        raise MoneyPathError(409, "export payments need a buyer address outside the exporter's "
                             "country")
    lane = conn.execute("SELECT * FROM lanes WHERE id = %s", (s["lane_id"],)).fetchone() \
        if s["lane_id"] else None
    product = (lane["product"] if lane else "perishable goods").replace("_", " ")
    route = f", {lane['origin_iata']} to {lane['dest_iata']} by air" if lane else ""
    desc = f"Export of goods: {product}{route}. Shipment {s['id']}"
    return ExportDetails(
        name=imp["name"], email=imp["email"],
        address={"line1": imp["address_line1"], "line2": imp["address_line2"] or "",
                 "city": imp["city"], "state": imp["state"] or "",
                 "postal_code": imp["postal_code"] or "", "country": imp["country"]},
        description=desc[:350])


# --- 1. terms -------------------------------------------------------------------------------

def freeze_terms(conn, sid: str, body: dict, actor_user: str, *,
                 proposal_id: str | None = None, provenance: dict | None = None) -> dict:
    """Typed terms (manual form) -> validated, canonicalised, hashed, approved (rule 7).
    `proposal_id`: the AI proposal the exporter started from (recorded, never trusted: the
    body is the exporter's confirmed form, validated here like any other)."""
    problems = terms_mod.validate(body)
    if problems:
        raise MoneyPathError(422, "; ".join(problems))
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        _require_org(conn, actor_user, s, "exporter")
        _need_state(s, "DRAFT")
        _payments_enabled(conn, s)
        if body["goods_value_minor"] != s["goods_value_minor"] or body["currency"] != s["currency"]:
            raise MoneyPathError(422, "terms goods value / currency differ from the shipment")
        export_details(conn, s)                 # refuse now if the buyer cannot be charged
        if proposal_id is not None and not conn.execute(
                "SELECT 1 FROM term_proposals WHERE id = %s AND shipment_id = %s"
                " AND status = 'proposed'", (proposal_id, sid)).fetchone():
            raise MoneyPathError(422, "that proposal does not belong to this shipment")
        h = canonical_hash(body)
        version = conn.execute("SELECT COALESCE(max(version), 0) + 1 AS v FROM terms"
                               " WHERE shipment_id = %s", (sid,)).fetchone()["v"]
        tid = new_id("trm")
        conn.execute(
            "INSERT INTO terms (id, shipment_id, version, body_json, body_canonical,"
            " canonical_hash, approved_by, approved_at, proposal_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, now(), %s)",
            (tid, sid, version, Jsonb(body), canonical(body).decode(), h, actor_user,
             proposal_id))
        conn.execute("UPDATE shipments SET terms_id = %s, deposit_pct_bp = %s WHERE id = %s",
                     (tid, body["deposit_pct_bp"], sid))
        audit.append(conn, f"user:{actor_user}", "terms.frozen",
                     {"terms_id": tid, "version": version, "canonical_hash": h,
                      "proposal_id": proposal_id, **({"provenance": provenance}
                                                     if provenance else {})},
                     shipment_id=sid)
        fire(conn, sid, "propose_terms", f"user:{actor_user}", {"terms_id": tid})
        fire(conn, sid, "approve_terms", f"user:{actor_user}", {"terms_id": tid})
    return {"terms_id": tid, "canonical_hash": h, "version": version}


# --- 2. quote -------------------------------------------------------------------------------

def _ensure_customer(conn, client, s: dict, ex: ExportDetails) -> str:
    imp = conn.execute("SELECT * FROM importers WHERE id = %s", (s["importer_id"],)).fetchone()
    if imp["stripe_customer_id"]:
        return imp["stripe_customer_id"]
    params = {"name": ex.name, "email": ex.email, "address": ex.stripe_address(),
              "shipping": {"name": ex.name, "address": ex.stripe_address()},
              "metadata": {**ROLE, "importer_id": imp["id"]}}
    cus = client.v1.customers.create(params=params, options=idem(
        f"importer:{imp['id']}", "customer_create", canonical_hash(params)[:12]))
    conn.execute("UPDATE importers SET stripe_customer_id = %s WHERE id = %s", (cus.id, imp["id"]))
    return cus.id


def _ensure_product(conn, client, s: dict) -> str:
    exp = conn.execute("SELECT * FROM exporters WHERE id = %s", (s["exporter_id"],)).fetchone()
    if exp["stripe_product_id"]:
        return exp["stripe_product_id"]
    prod = client.v1.products.create(params={
        "name": "Cold-chain shipment", "metadata": {**ROLE, "exporter_id": exp["id"]},
    }, options=idem(f"exporter:{exp['id']}", "product_create"))
    conn.execute("UPDATE exporters SET stripe_product_id = %s WHERE id = %s", (prod.id, exp["id"]))
    return prod.id


def create_quote(conn, client, sid: str, actor_user: str) -> dict:
    s = _shipment(conn, sid)
    _require_org(conn, actor_user, s, "exporter")
    _need_state(s, "TERMS_APPROVED")
    _payments_enabled(conn, s)
    t = _terms(conn, s)
    ex = export_details(conn, s)
    tag = t["canonical_hash"][:16]
    refs = _refs(conn, sid)
    customer = _ensure_customer(conn, client, s, ex)
    product = _ensure_product(conn, client, s)
    conn.commit()                                   # keep Stripe ids even if a later call fails
    md = {**ROLE, "shipment_id": sid, "terms_hash": t["canonical_hash"],
          "terms_id": t["id"]}
    quote_id = refs["quote_id"]
    if not quote_id:
        q = client.v1.quotes.create(params={
            "customer": customer,
            "line_items": [{"price_data": {"product": product, "currency": s["currency"],
                                           "unit_amount": s["goods_value_minor"]},
                            "quantity": 1}],
            "description": (f"{ex.description}. Terms {t['canonical_hash'][:16]}: "
                            f"{terms_mod.summary(t['body_json'])}")[:500],
            "metadata": md,
        }, options=idem(sid, "quote_create", tag))
        quote_id = q.id
        _set_refs(conn, sid, quote_id=quote_id, customer_id=customer, quote_status=q.status)
        conn.commit()
    q = client.v1.quotes.retrieve(quote_id)
    if q.status == "draft":
        q = client.v1.quotes.finalize_quote(quote_id, options=idem(sid, "quote_finalize", tag))
    with conn.transaction():
        _set_refs(conn, sid, quote_status=q.status)
        audit.append(conn, f"user:{actor_user}", "stripe.quote_finalized",
                     {"quote_id": quote_id, "terms_hash": t["canonical_hash"],
                      "amount_minor": s["goods_value_minor"]}, shipment_id=sid)
        fire(conn, sid, "finalise_quote", f"user:{actor_user}",
                              {"quote_id": quote_id})
    return {"quote_id": quote_id, "status": q.status}


# --- 3. acceptance --------------------------------------------------------------------------

def accept(conn, client, sid: str, importer_user: str, hash_seen: str) -> dict:
    """The importer accepts the EXACT hash they were shown (rule 8)."""
    s = _shipment(conn, sid)
    _need_state(s, "QUOTED")
    u = conn.execute("SELECT * FROM users WHERE id = %s", (importer_user,)).fetchone()
    if u is None or u["party"] != "importer" or u["org_id"] != s["importer_id"]:
        raise MoneyPathError(403, "only the shipment's importer can accept")
    t = _terms(conn, s)
    if hash_seen != t["canonical_hash"]:
        audit.append(conn, f"user:{importer_user}", "terms.accept_rejected",
                     {"hash_seen": str(hash_seen)[:64], "terms_hash": t["canonical_hash"]},
                     shipment_id=sid)
        conn.commit()
        raise MoneyPathError(409, "the terms changed since you viewed them; reload and review")
    refs = _refs(conn, sid)
    q = client.v1.quotes.retrieve(refs["quote_id"])
    if q.status != "accepted":
        q = client.v1.quotes.accept(refs["quote_id"],
                                    options=idem(sid, "quote_accept", t["canonical_hash"][:16]))
    invoice_id = q.invoice if isinstance(q.invoice, str) else q.invoice.id
    ex = export_details(conn, s)
    custom = [{"name": "Terms hash", "value": t["canonical_hash"][:16]},
              {"name": "Shipment", "value": sid},
              {"name": "Trust level", "value": f"{s['trust_level']} device-signed log"}]
    exp = conn.execute("SELECT iec_code FROM exporters WHERE id = %s",
                       (s["exporter_id"],)).fetchone()
    if exp["iec_code"]:
        custom.append({"name": "Exporter IEC", "value": exp["iec_code"]})
    inv_params = {
        "collection_method": "send_invoice", "days_until_due": DAYS_UNTIL_DUE,
        "auto_advance": False,
        "description": f"{ex.description}. Balance after deposit and any temperature adjustment.",
        "custom_fields": custom[:4],
        "footer": f"Evidence and terms: {base_url()}/shipments/{sid}",
        "metadata": {**ROLE, "shipment_id": sid, "terms_hash": t["canonical_hash"]},
    }
    client.v1.invoices.update(invoice_id, params=inv_params,
                              options=idem(sid, "invoice_configure",
                                           canonical_hash(inv_params)[:12]))
    with conn.transaction():
        conn.execute("UPDATE terms SET accepted_by = %s, accepted_at = now(), accepted_hash = %s"
                     " WHERE id = %s AND accepted_at IS NULL",
                     (importer_user, hash_seen, t["id"]))
        _set_refs(conn, sid, invoice_id=invoice_id, quote_status="accepted")
        audit.append(conn, f"user:{importer_user}", "terms.accepted",
                     {"terms_hash": hash_seen, "quote_id": refs["quote_id"],
                      "invoice_id": invoice_id}, shipment_id=sid)
        fire(conn, sid, "accept", f"user:{importer_user}",
                              {"terms_hash": hash_seen})
    return {"invoice_id": invoice_id}


# --- 4. deposit -----------------------------------------------------------------------------

def deposit_session(conn, client, sid: str, importer_user: str) -> dict:
    s = _shipment(conn, sid)
    _need_state(s, "ACCEPTED")
    _payments_enabled(conn, s)
    u = conn.execute("SELECT * FROM users WHERE id = %s", (importer_user,)).fetchone()
    if u is None or u["party"] != "importer" or u["org_id"] != s["importer_id"]:
        raise MoneyPathError(403, "only the shipment's importer pays the deposit")
    refs = _refs(conn, sid)
    if refs["deposit_paid_at"]:
        raise MoneyPathError(409, "deposit already paid")
    t = _terms(conn, s)
    amount = terms_mod.deposit_minor(t["body_json"])
    if amount == 0:
        raise MoneyPathError(409, "these terms have no deposit")
    if refs["deposit_session_id"]:                  # reuse an open session (no second charge)
        old = client.v1.checkout.sessions.retrieve(refs["deposit_session_id"])
        if old.status == "open":
            return {"session_id": old.id, "url": old.url, "amount_minor": amount}
        if old.status == "complete":
            raise MoneyPathError(409, "deposit payment is being confirmed")
    ex = export_details(conn, s)
    attempt = conn.execute("SELECT count(*) AS n FROM audit_log WHERE shipment_id = %s AND"
                           " action = 'stripe.deposit_session'", (sid,)).fetchone()["n"] + 1
    md = {**ROLE, "shipment_id": sid, "kind": "deposit", "terms_hash": t["canonical_hash"]}
    params = {
        "mode": "payment",
        "customer": refs["customer_id"],
        "line_items": [{"price_data": {
            "currency": s["currency"], "unit_amount": amount,
            "product_data": {"name": f"Deposit ({t['body_json']['deposit_pct_bp'] / 100:g}%) - "
                                     f"shipment {sid}",
                             "description": ex.description}},
            "quantity": 1}],
        "allowed_payment_method_types": ["card"],
        "billing_address_collection": "required",
        "customer_update": {"address": "auto", "name": "auto"},
        "payment_intent_data": {
            "description": f"{ex.description}. Deposit under terms {t['canonical_hash'][:16]}",
            "shipping": {"name": ex.name, "address": ex.stripe_address()},
            "metadata": md,
        },
        "invoice_creation": {"enabled": True, "invoice_data": {
            "description": f"Deposit receipt. {ex.description}", "metadata": md}},
        "metadata": md,
        "success_url": f"{base_url()}/shipments/{sid}?deposit=success",
        "cancel_url": f"{base_url()}/shipments/{sid}?deposit=cancelled",
    }
    # Key = attempt + hash of the exact request: a retry of the same request is deduplicated,
    # a changed request (new URL, new terms) never collides with an earlier key.
    cs = client.v1.checkout.sessions.create(
        params=params, options=idem(sid, "deposit_session",
                                    f"{attempt}:{canonical_hash(params)[:12]}"))
    with conn.transaction():
        _set_refs(conn, sid, deposit_session_id=cs.id, deposit_minor=amount)
        audit.append(conn, f"user:{importer_user}", "stripe.deposit_session",
                     {"session_id": cs.id, "amount_minor": amount, "attempt": attempt},
                     shipment_id=sid)
    return {"session_id": cs.id, "url": cs.url, "amount_minor": amount}


def record_deposit(conn, client, session_id: str, actor: str) -> str:
    """Called from the webhook with a session id. Re-fetches the session; acts only on what
    Stripe says now. Returns an outcome string for the event log."""
    cs = client.v1.checkout.sessions.retrieve(session_id)
    md = cs.metadata.to_dict() if hasattr(cs.metadata, "to_dict") else dict(cs.metadata or {})
    sid = md.get("shipment_id")
    if md.get("kind") != "deposit" or not sid:
        return "ignored:not_a_deposit"
    if cs.payment_status != "paid":
        return f"ignored:payment_status_{cs.payment_status}"
    pi = cs.payment_intent if isinstance(cs.payment_intent, str) else cs.payment_intent.id
    s = _shipment(conn, sid)
    refs = _refs(conn, sid)
    t = _terms(conn, s)
    expected = terms_mod.deposit_minor(t["body_json"])

    def refund(step: str, action: str, outcome: str, **extra) -> str:
        """Money we must not keep goes straight back, once (keyed by payment)."""
        client.v1.refunds.create(params={"payment_intent": pi, "reason": "duplicate"
                                          if step == "duplicate_refund" else "requested_by_customer",
                                          "metadata": {**ROLE, "shipment_id": sid}},
                                 options=idem(sid, step, pi))
        audit.append(conn, actor, action, {"payment_intent": pi, "session_id": session_id,
                                           **extra}, shipment_id=sid)
        conn.commit()
        return outcome

    # The session must be one THIS shipment created, for its customer, in payment mode.
    ours = conn.execute("SELECT 1 FROM audit_log WHERE shipment_id = %s AND action ="
                        " 'stripe.deposit_session' AND payload_json->>'session_id' = %s",
                        (sid, session_id)).fetchone()
    cust = cs.customer if isinstance(cs.customer, str) or cs.customer is None else cs.customer.id
    if not ours or cs.mode != "payment" or cust != refs["customer_id"]:
        audit.append(conn, actor, "stripe.deposit_unknown_session",
                     {"session_id": session_id, "mode": str(cs.mode)}, shipment_id=sid)
        conn.commit()
        return "rejected:unknown_session"
    if refs["deposit_paid_at"]:
        if refs["deposit_payment_intent"] == pi:
            return "duplicate:same_payment"
        # Edge case: a second deposit was charged. Refund it in full; never keep it.
        return refund("duplicate_refund", "stripe.duplicate_deposit_refunded",
                      "refunded:duplicate_deposit")
    if cs.amount_total != expected or cs.currency != s["currency"] or \
            md.get("terms_hash") != t["canonical_hash"]:
        return refund("mismatch_refund", "stripe.deposit_mismatch_refunded",
                      "refunded:amount_or_terms_mismatch",
                      amount_total=cs.amount_total, expected=expected)
    if s["state"] != "ACCEPTED":
        # e.g. cancelled while the importer was in Checkout: the money goes back.
        return refund("state_refund", "stripe.deposit_refunded_wrong_state",
                      f"refunded:state_{s['state']}", state=s["state"])

    # Negative line on the draft invoice, added once (rule 12.4: list lines, skip if present).
    invoice_id = refs["invoice_id"]
    line_id = None
    for item in client.v1.invoice_items.list(params={"invoice": invoice_id, "limit": 100}).data:
        imd = item.metadata.to_dict() if hasattr(item.metadata, "to_dict") else dict(item.metadata)
        if imd.get("kind") == "deposit_credit":
            line_id = item.id
    if line_id is None:
        item = client.v1.invoice_items.create(params={
            "customer": refs["customer_id"], "invoice": invoice_id, "amount": -expected,
            "currency": s["currency"], "description": "Less deposit paid",
            "metadata": {**ROLE, "shipment_id": sid, "kind": "deposit_credit",
                         "checkout_session": session_id, "payment_intent": pi},
        }, options=idem(sid, "deposit_credit"))
        line_id = item.id
    # Read the draft back from Stripe: the page shows Stripe's own total, not our arithmetic.
    inv = client.v1.invoices.retrieve(invoice_id)
    raced = None
    with conn.transaction():
        # Check and write under one lock: a concurrent delivery cannot record a second deposit.
        locked = _shipment(conn, sid, lock=True)
        now_refs = conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s",
                                (sid,)).fetchone()
        if now_refs["deposit_paid_at"]:
            raced = "same" if now_refs["deposit_payment_intent"] == pi else "other"
        elif locked["state"] != "ACCEPTED":
            raced = "state"
        else:
            conn.execute(
                "UPDATE stripe_refs SET deposit_payment_intent = %s, deposit_paid_at = now(),"
                " deposit_line_id = %s, deposit_minor = %s, deposit_session_id = %s,"
                " invoice_total_minor = %s, invoice_checked_at = now(),"
                " updated_at = now() WHERE shipment_id = %s",
                (pi, line_id, expected, session_id, inv.total, sid))
            audit.append(conn, actor, "stripe.deposit_paid",
                         {"session_id": session_id, "payment_intent": pi, "amount_minor": expected,
                          "invoice_line": line_id, "invoice_total_minor": inv.total},
                         shipment_id=sid)
            if inv.total != s["goods_value_minor"] - expected:
                audit.append(conn, actor, "stripe.invoice_total_mismatch",
                             {"invoice_id": invoice_id, "stripe_total": inv.total,
                              "expected": s["goods_value_minor"] - expected}, shipment_id=sid)
            shipment_machine.fire(conn, sid, "deposit_paid", actor, {"payment_intent": pi})
    if raced == "same":
        return "duplicate:same_payment"
    if raced == "other":
        return refund("duplicate_refund", "stripe.duplicate_deposit_refunded",
                      "refunded:duplicate_deposit")
    if raced == "state":
        return refund("state_refund", "stripe.deposit_refunded_wrong_state",
                      f"refunded:state_{locked['state']}", state=locked["state"])
    return "processed:deposit_paid"
