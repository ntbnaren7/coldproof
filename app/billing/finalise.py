"""Finalise and settle on the exporter's Stripe account (HANDOFF 12.2, 12.4, 13.1, 17A step 8).

IN_REVIEW_WINDOW --window ends (or admin "end now")--> finalise --> FINALISED
IN_REVIEW_WINDOW --formal query by either party-----> MANUAL_REVIEW (finalisation paused)
MANUAL_REVIEW    --both parties sign off the amount--> finalise --> FINALISED
FINALISED        --invoice.paid (re-fetched)--------> SETTLED --> one platform meter event

The finalise job is safe to re-run at any point (crash, double click, two workers):
  1. the temperature line is added only if no line with metadata.kind=temp_adjustment and this
     adjustment id is on the draft (list first, rule 12.4) and the create carries a fixed key;
  2. the draft total read back from Stripe must equal OUR expected total to the cent, else
     nothing is finalised (audit `stripe.invoice_total_mismatch`, 409);
  3. finalize / send carry fixed idempotency keys and are skipped when Stripe says done;
  4. the state change happens last, under the shipment row lock, exactly once.
Amounts come only from stored rows: goods value, the deposit Stripe confirmed, and the
adjustment the rules engine recorded from verified readings. Nothing is recomputed here.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from app import crypto, audit
from app.billing.money_path import (
    ROLE, MoneyPathError, _refs, _set_refs, _shipment, _terms, base_url, fire)
from app.billing.stripe_client import idem
from app.canonical import canonical_hash
from app.config import settings
from app.ids import new_id
from app.state_machine import shipment_machine

FINALISABLE = ("IN_REVIEW_WINDOW", "MANUAL_REVIEW")
PARTIES = ("exporter", "importer")


def _md(obj) -> dict:
    m = getattr(obj, "metadata", None) or {}
    return m.to_dict() if hasattr(m, "to_dict") else dict(m)


def money(minor: int, currency: str = "usd") -> str:
    sign = "-" if minor < 0 else ""
    return f"{sign}{'$' if currency == 'usd' else currency.upper() + ' '}{abs(minor) / 100:,.2f}"


def _party_of(conn, user_id: str, s: dict) -> str:
    """The acting user's side on THIS shipment (rule 19, G13); anything else is refused."""
    u = conn.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
    if u and u["party"] == "exporter" and u["org_id"] == s["exporter_id"]:
        return "exporter"
    if u and u["party"] == "importer" and u["org_id"] == s["importer_id"]:
        return "importer"
    raise MoneyPathError(403, "only this shipment's exporter or importer can do this")


# --- what the invoice must say ----------------------------------------------------------------

def basis(conn, sid: str) -> dict[str, Any]:
    """Expected invoice, from stored rows only. `hash` pins exactly what a party signs off."""
    s = _shipment(conn, sid)
    refs = _refs(conn, sid)
    t = _terms(conn, s)
    adj = conn.execute("SELECT * FROM adjustments WHERE shipment_id = %s", (sid,)).fetchone()
    from app.verifier import service as verifier
    ver = verifier.latest(conn, sid)
    deposit = (refs["deposit_minor"] or 0) if refs["deposit_paid_at"] else 0
    discount = adj["discount_minor"] if adj else 0
    sellers = conn.execute("SELECT id, amount_minor, reason, offer_id FROM seller_adjustments"
                           " WHERE shipment_id = %s ORDER BY created_at, id", (sid,)).fetchall()
    seller_minor = sum(x["amount_minor"] for x in sellers)
    total = s["goods_value_minor"] - deposit - discount - seller_minor
    claims = conn.execute("SELECT against, bearer FROM claims WHERE shipment_id = %s"
                          " ORDER BY leg", (sid,)).fetchall()
    if adj is not None and adj["discount_minor"] > 0:
        note = (f"Temperature adjustment tier {adj['tier']} ({adj['pct_bp'] / 100:g}%) from the "
                "verified log")
    elif adj is not None:
        note = "Verified log: no temperature adjustment on the exporter's legs"
        for c in claims:
            note += f"; claim opened for the {c['bearer']} against the {c['against']}"
    elif ver is not None and ver["verdict"] != "pass":
        note = (f"Evidence did not verify (verdict {ver['verdict']}): no temperature "
                "adjustment; the invoice stays as agreed")
    else:
        note = "No temperature adjustment"
    agreed = [x for x in sellers if x["offer_id"]]
    plain = [x for x in sellers if not x["offer_id"]]
    if plain:
        note += (f"; seller's adjustment {money(sum(x['amount_minor'] for x in plain), s['currency'])}"
                 " before issue")
    if agreed:
        note += (f"; settlement agreed by both parties after review, "
                 f"{money(sum(x['amount_minor'] for x in agreed), s['currency'])} off the computed "
                 "balance (evidence findings remain on record)")
    b = {"shipment_id": sid, "currency": s["currency"], "goods_minor": s["goods_value_minor"],
         "deposit_minor": deposit, "discount_minor": discount, "total_minor": total,
         "adjustment_id": adj["id"] if adj else None, "terms_hash": t["canonical_hash"],
         "verification_id": ver["id"] if ver else None,
         "verdict": ver["verdict"] if ver else None,
         "seller_minor": seller_minor, "seller_adjustment_ids": [x["id"] for x in sellers]}
    return {**b, "hash": canonical_hash(b), "note": note, "adjustment": adj,
            "sellers": sellers}


def _chain_head(conn, sid: str) -> str:
    row = conn.execute("SELECT chain_head FROM checkpoints WHERE shipment_id = %s AND"
                       " kind = 'delivery' ORDER BY server_received_at DESC LIMIT 1",
                       (sid,)).fetchone()
    return row["chain_head"] if row else "none"


def _adjustment_text(adj: dict) -> str:
    """Line wording from the stored facts (HANDOFF 12.2), e.g. 'tier 2: 95 min above 4 °C ...'."""
    f = adj["explanation_facts_json"] or {}
    borne = [x for x in f.get("legs") or [] if x.get("bearer") == "exporter" and x.get("mdm")]
    mins = sum(x.get("counted_minutes") or 0 for x in borne)
    peaks = [x["peak_mC"] for x in borne if x.get("peak_mC") is not None]
    peak = max(peaks) if peaks else None
    mdm = adj["exporter_mdm"]
    where = " and ".join(f"{x['leg']}'s leg" if x["leg"] != "carrier" else "carrier leg"
                         for x in borne) or "exporter's leg"
    parts = [f"Temperature adjustment, tier {adj['tier']}: {mins} min out of range ({where})"]
    if peak is not None:
        parts.append(f"peak {peak / 1000:.1f} °C")
    parts.append(f"{mdm / 1000:g} degree-minutes")
    return ", ".join(parts)[:500]


# --- review window ----------------------------------------------------------------------------

def open_review_window(conn, sid: str, review_window_s: int) -> None:
    """Called in the rules transaction when the shipment enters IN_REVIEW_WINDOW."""
    conn.execute("INSERT INTO stripe_refs (shipment_id) VALUES (%s) ON CONFLICT DO NOTHING",
                 (sid,))
    conn.execute("UPDATE stripe_refs SET review_ends_at = now() + make_interval(secs => %s),"
                 " updated_at = now() WHERE shipment_id = %s", (review_window_s, sid))


def window_ended(refs: dict, now: datetime | None = None) -> bool:
    end = refs["review_ends_at"]
    return end is not None and end <= (now or datetime.now(UTC))


# --- formal query and sign-off ----------------------------------------------------------------

def _mail_both(conn, s: dict, kind: str, subject: str, body: str) -> None:
    parties = conn.execute(
        "SELECT 'exporter' AS party, u.email FROM users u WHERE u.org_id = %s"
        " AND u.party = 'exporter'"
        " UNION ALL SELECT 'importer', i.email FROM importers i WHERE i.id = %s",
        (s["exporter_id"], s["importer_id"])).fetchall()
    for p in parties:
        if p["email"]:
            conn.execute("INSERT INTO outbox (id, shipment_id, to_party, to_email, kind, subject,"
                         " body) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                         (new_id("msg"), s["id"], p["party"], p["email"], kind,
                          f"[ColdProof] {subject} - {s['id']}", body))


def raise_query(conn, sid: str, user_id: str, reason: str, *,
                proposed_balance_minor: int | None = None, airline_claim: bool = False) -> dict:
    """Pause finalisation. Optionally propose the balance in the same step (step 9b): the
    proposal becomes the first settlement offer, with the query's reason."""
    from app.billing import negotiation
    reason = (reason or "").strip()
    if not 5 <= len(reason) <= 2000:
        raise MoneyPathError(422, "say what is wrong (5 to 2000 characters)")
    if proposed_balance_minor is not None:
        negotiation._validate(proposed_balance_minor, reason[:280])
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        party = _party_of(conn, user_id, s)
        if s["state"] != "IN_REVIEW_WINDOW":
            raise MoneyPathError(409, f"a formal query is only possible in the review window "
                                 f"(state {s['state']})")
        refs = _refs(conn, sid)
        if window_ended(refs) or refs["finalising_at"]:
            raise MoneyPathError(409, "the review window has ended")
        if proposed_balance_minor is not None:
            cur = basis(conn, sid)["total_minor"]
            if not 0 <= proposed_balance_minor <= cur:
                raise MoneyPathError(409, "the proposed balance must be between $0 and the "
                                     f"current {money(max(cur, 0), s['currency'])}; nothing "
                                     "was sent (raise the query again with a valid amount, or "
                                     "without one)")
        qid = new_id("qry")
        conn.execute("INSERT INTO review_queries (id, shipment_id, party, user_id, reason,"
                     " airline_claim) VALUES (%s, %s, %s, %s, %s, %s)",
                     (qid, sid, party, user_id, reason, bool(airline_claim)))
        audit.append(conn, f"user:{user_id}", "review.formal_query",
                     {"query_id": qid, "party": party, "airline_claim": bool(airline_claim),
                      "reason_hash": canonical_hash({"reason": reason})}, shipment_id=sid)
        fire(conn, sid, "formal_query", f"user:{user_id}", {"query_id": qid})
        offer = None
        if proposed_balance_minor is not None:
            offer = negotiation._insert_offer(
                conn, _shipment(conn, sid), party, user_id, proposed_balance_minor,
                reason[:280], airline_claim, qid)
        _mail_both(conn, s, "formal_query", "Formal query raised",
                   f"The {party} raised a formal query on shipment {sid}. Finalisation is "
                   f"paused until both parties sign off.\n\nQuery: {reason}")
    return {"query_id": qid, "state": "MANUAL_REVIEW", "offer": offer}


def signoffs(conn, sid: str, basis_hash: str) -> dict[str, dict]:
    rows = conn.execute("SELECT * FROM review_signoffs WHERE shipment_id = %s AND"
                        " basis_hash = %s", (sid, basis_hash)).fetchall()
    return {r["party"]: r for r in rows}


def sign_off(conn, sid: str, user_id: str, basis_hash_seen: str, amount_seen: int,
             note: str | None = None) -> dict:
    """A party agrees to finalise at the exact amount they were shown (like accepting terms)."""
    note = (note or "").strip()[:2000] or None
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        party = _party_of(conn, user_id, s)
        if s["state"] != "MANUAL_REVIEW":
            raise MoneyPathError(409, f"sign-off is only for manual review (state {s['state']})")
        b = basis(conn, sid)
        if basis_hash_seen != b["hash"] or amount_seen != b["total_minor"]:
            raise MoneyPathError(409, "the amount changed since you viewed it; reload and review")
        if b["total_minor"] < 0:
            raise MoneyPathError(409, "the deposit is larger than the adjusted total: the "
                                 "exporter must settle the difference outside this invoice")
        if party in signoffs(conn, sid, b["hash"]):
            raise MoneyPathError(409, f"the {party} has already signed off")
        oid = new_id("sgn")
        conn.execute("INSERT INTO review_signoffs (id, shipment_id, party, user_id,"
                     " amount_seen_minor, basis_hash, note) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                     (oid, sid, party, user_id, amount_seen, b["hash"], note))
        audit.append(conn, f"user:{user_id}", "review.signed_off",
                     {"signoff_id": oid, "party": party, "basis_hash": b["hash"],
                      "amount_minor": amount_seen}, shipment_id=sid)
        both = set(signoffs(conn, sid, b["hash"])) == set(PARTIES)
    return {"signoff_id": oid, "party": party, "both_signed": both}


# --- finalise ---------------------------------------------------------------------------------

def finalise(conn, client, sid: str, actor: str, *, end_window_now: bool = False) -> dict:
    """Adjustment line -> evidence fields -> check total -> finalize -> send -> FINALISED."""
    s = _shipment(conn, sid)
    refs = _refs(conn, sid)
    if s["state"] in ("FINALISED", "SETTLED") and refs["sent_at"]:
        return {"status": "already_finalised", "invoice_id": refs["invoice_id"]}
    if s["state"] not in FINALISABLE:
        raise MoneyPathError(409, f"nothing to finalise in state {s['state']}")
    if not refs["invoice_id"]:
        raise MoneyPathError(409, "no Stripe invoice for this shipment")
    b = basis(conn, sid)
    trigger = "review_window_end"
    if end_window_now and not window_ended(refs) and not (settings.demo_mode and s["is_demo"]):
        # The parties' right to raise a formal query is part of the terms: only a demo may
        # cut the window short (HANDOFF 13.1 "demo shortcut").
        raise MoneyPathError(403, "ending the review window early is a demo-only shortcut")
    if s["state"] == "IN_REVIEW_WINDOW":
        if not window_ended(refs) and not end_window_now:
            raise MoneyPathError(409, f"the review window is open until "
                                 f"{refs['review_ends_at']:%Y-%m-%d %H:%M} UTC")
    else:
        trigger = "manual_signoff"
        if set(signoffs(conn, sid, b["hash"])) != set(PARTIES):
            raise MoneyPathError(409, "both the exporter and the importer must sign off first")
    if b["total_minor"] < 0:
        raise MoneyPathError(409, "the deposit is larger than the adjusted total (rule 5)")
    from_state = s["state"]
    with conn.transaction():
        # Claim under the row lock BEFORE any Stripe write: a formal query racing this job
        # either lands first (we stop here) or is refused once the claim is set.
        locked = _shipment(conn, sid, lock=True)
        cur = conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s",
                           (sid,)).fetchone()
        if locked["state"] != from_state:
            raise MoneyPathError(409, f"the shipment moved to {locked['state']} meanwhile")
        if from_state == "IN_REVIEW_WINDOW" and not window_ended(cur):
            if not end_window_now:
                raise MoneyPathError(409, "the review window is still open")
            audit.append(conn, actor, "review.window_ended_early",
                         {"was_until": cur["review_ends_at"].isoformat()}, shipment_id=sid)
            _set_refs(conn, sid, review_ends_at=datetime.now(UTC))
        if from_state == "MANUAL_REVIEW" and \
                set(signoffs(conn, sid, basis(conn, sid)["hash"])) != set(PARTIES):
            raise MoneyPathError(409, "both the exporter and the importer must sign off first")
        conn.execute("UPDATE stripe_refs SET finalising_at = COALESCE(finalising_at, now())"
                     " WHERE shipment_id = %s", (sid,))
    conn.commit()

    invoice_id = refs["invoice_id"]
    adj = b["adjustment"]
    line_id = refs["adjustment_line_id"]
    inv = client.v1.invoices.retrieve(invoice_id)
    if inv.status == "draft":
        # 1. the temperature line and any seller's adjustments, once each (list first; fixed
        #    key on every create)
        present = [_md(item) | {"_id": item.id} for item in client.v1.invoice_items.list(
            params={"invoice": invoice_id, "limit": 100}).data]
        for x in b["sellers"]:
            if not any(m.get("kind") == "seller_adjustment" and m.get("seller_adjustment_id")
                       == x["id"] for m in present):
                client.v1.invoice_items.create(params={
                    "customer": refs["customer_id"], "invoice": invoice_id,
                    "amount": -x["amount_minor"], "currency": s["currency"],
                    "description": (x["reason"] if x["offer_id"]
                                    else f"Seller's adjustment: {x['reason']}")[:500],
                    "metadata": {**ROLE, "shipment_id": sid, "kind": "seller_adjustment",
                                 "seller_adjustment_id": x["id"]},
                }, options=idem(sid, "seller_adjustment", x["id"]))
        if adj is not None and adj["discount_minor"] > 0:
            line_id = next((m["_id"] for m in present if m.get("kind") == "temp_adjustment"
                            and m.get("adjustment_id") == adj["id"]), None)
            if line_id is None:
                item = client.v1.invoice_items.create(params={
                    "customer": refs["customer_id"], "invoice": invoice_id,
                    "amount": -adj["discount_minor"], "currency": s["currency"],
                    "description": _adjustment_text(adj),
                    "metadata": {**ROLE, "shipment_id": sid, "kind": "temp_adjustment",
                                 "adjustment_id": adj["id"], "tier": str(adj["tier"]),
                                 "mdm": str(adj["exporter_mdm"]),
                                 "rules_version": adj["rules_version"]},
                }, options=idem(sid, "adjustment", adj["id"]))
                line_id = item.id
        # 2. evidence on the invoice (<= 4 custom fields) + footer
        exp = conn.execute("SELECT iec_code FROM exporters WHERE id = %s",
                           (s["exporter_id"],)).fetchone()
        custom = [{"name": "Terms hash", "value": b["terms_hash"][:16]},
                  {"name": "Chain head", "value": _chain_head(conn, sid)[:16]},
                  {"name": "Trust level", "value": f"{s['trust_level']} device-signed log"}]
        custom.append({"name": "Exporter IEC", "value": exp["iec_code"]} if exp["iec_code"]
                      else {"name": "Shipment", "value": sid})
        replayed = conn.execute("SELECT 1 FROM checkpoints WHERE shipment_id = %s AND replay"
                                " LIMIT 1", (sid,)).fetchone() is not None
        keys = "; ".join(
            f"{r['device_id']} {crypto.key_fingerprint(r['public_key_pem'])[:32]}" for r in
            conn.execute("SELECT sd.device_id, d.public_key_pem FROM shipment_devices sd"
                         " JOIN devices d ON d.id = sd.device_id WHERE sd.shipment_id = %s"
                         " ORDER BY sd.position", (sid,)))
        params = {"custom_fields": custom,
                  "footer": (("DEMO REPLAY (scenario-timed scans, labelled). " if replayed
                              else "") + f"{b['note']}. Shipment {sid}. Evidence, terms and the signed "
                             f"temperature log: {base_url()}/e/{s['evidence_token']}"
                             + (f". Logger key fingerprint (sha256): {keys}" if keys else ""))[:5000],
                  "metadata": {**ROLE, "shipment_id": sid, "terms_hash": b["terms_hash"],
                               "basis_hash": b["hash"]}}
        inv = client.v1.invoices.update(invoice_id, params=params, options=idem(
            sid, "invoice_evidence", canonical_hash(params)[:12]))
        inv = client.v1.invoices.retrieve(invoice_id)     # Stripe's own total, not ours
        if inv.total != b["total_minor"] or inv.currency != s["currency"]:
            _mismatch(conn, actor, sid, invoice_id, inv.total, b["total_minor"])
        # 3. finalise (fixed key: a retry returns the same result)
        inv = client.v1.invoices.finalize_invoice(
            invoice_id, params={"auto_advance": False}, options=idem(sid, "finalize"))
    elif inv.status not in ("open", "paid"):
        raise MoneyPathError(409, f"Stripe invoice is {inv.status}; a person must decide")
    if inv.total != b["total_minor"]:
        _mismatch(conn, actor, sid, invoice_id, inv.total, b["total_minor"])
    # 4. send (Stripe e-mails the hosted invoice page; card + 3DS there)
    if inv.status == "open" and not refs["sent_at"]:
        inv = client.v1.invoices.send_invoice(invoice_id, options=idem(sid, "send"))

    with conn.transaction():
        locked = _shipment(conn, sid, lock=True)
        now_refs = conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s",
                                (sid,)).fetchone()
        conn.execute(
            "UPDATE stripe_refs SET adjustment_line_id = %s, adjustment_minor = %s,"
            " invoice_status = %s, invoice_number = %s, hosted_invoice_url = %s,"
            " invoice_pdf = %s, invoice_total_minor = %s, invoice_checked_at = now(),"
            " finalized_at = COALESCE(finalized_at, now()), sent_at = COALESCE(sent_at, now()),"
            " updated_at = now() WHERE shipment_id = %s",
            (line_id, b["discount_minor"], inv.status, getattr(inv, "number", None),
             getattr(inv, "hosted_invoice_url", None), getattr(inv, "invoice_pdf", None),
             inv.total, sid))
        moved = False
        if inv.status == "paid" and not now_refs["paid_at"]:
            # e.g. a $0 balance: Stripe marks it paid on finalisation. Record it as paid.
            _set_refs(conn, sid, paid_at=datetime.now(UTC), amount_paid_minor=inv.amount_paid)
        if locked["state"] == from_state and not now_refs["sent_at"]:
            moved = True
            audit.append(conn, actor, "stripe.invoice_finalized", {
                "invoice_id": invoice_id, "number": getattr(inv, "number", None),
                "total_minor": inv.total, "basis_hash": b["hash"],
                "adjustment_line": line_id, "discount_minor": b["discount_minor"]},
                shipment_id=sid)
            shipment_machine.fire(conn, sid, trigger, actor,
                                  {"invoice_id": invoice_id, "basis_hash": b["hash"]})
            from app.billing import negotiation       # offers not taken up close with issue
            negotiation.close_open(conn, sid, "outdated", None)
            _mail_both(conn, locked, "invoice", "Invoice finalised",
                       f"Invoice {getattr(inv, 'number', None) or invoice_id} for shipment "
                       f"{sid}: {money(inv.total, s['currency'])} due.\n{b['note']}.\n"
                       f"Pay online: {getattr(inv, 'hosted_invoice_url', None) or '-'}\n"
                       f"Evidence: {base_url()}/shipments/{sid}")
        if moved and (now_refs["paid_at"] or inv.status == "paid"):
            # Paid before this transaction committed (webhook won the race): settle now.
            _settle(conn, locked, sid, actor, invoice_id)
    return {"status": inv.status, "invoice_id": invoice_id, "total_minor": inv.total,
            "number": getattr(inv, "number", None),
            "hosted_invoice_url": getattr(inv, "hosted_invoice_url", None)}


def _mismatch(conn, actor, sid, invoice_id, stripe_total, expected) -> None:
    audit.append(conn, actor, "stripe.invoice_total_mismatch",
                 {"invoice_id": invoice_id, "stripe_total": stripe_total, "expected": expected},
                 shipment_id=sid)
    conn.commit()
    raise MoneyPathError(409, f"Stripe's invoice total {stripe_total} differs from the expected "
                         f"{expected}: not finalised; a person must check the invoice")


def finalise_due(conn, client_for: Any, actor: str = "job:finalise") -> list[tuple[str, str]]:
    """Sweep: finalise every shipment whose review window has ended. Errors are reported per
    shipment and never stop the others."""
    rows = conn.execute("SELECT s.id FROM shipments s JOIN stripe_refs r ON r.shipment_id = s.id"
                        " WHERE s.state = 'IN_REVIEW_WINDOW' AND r.review_ends_at <= now()"
                        " ORDER BY r.review_ends_at").fetchall()
    out = []
    for r in rows:
        try:
            res = finalise(conn, client_for(r["id"]), r["id"], actor)
            conn.commit()
            out.append((r["id"], res["status"]))
        except MoneyPathError as e:
            conn.rollback()
            out.append((r["id"], f"error:{e.message}"))
        except Exception as e:  # noqa: BLE001 - one bad shipment never stops the others
            conn.rollback()
            out.append((r["id"], f"error:{type(e).__name__}"))
    return out


# --- invoice.paid -> SETTLED -> platform meter ------------------------------------------------

def record_paid(conn, client, invoice_id: str, actor: str) -> str:
    """Webhook hint -> re-fetch the invoice -> act only if Stripe says it is paid and it is the
    invoice this shipment owns."""
    inv = client.v1.invoices.retrieve(invoice_id)
    sid = _md(inv).get("shipment_id")
    if not sid:
        return "ignored:no_shipment"
    refs = conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s", (sid,)).fetchone()
    if refs is None or refs["invoice_id"] != invoice_id:
        # A deposit receipt (Checkout's own invoice) or someone else's invoice: not the balance.
        return "ignored:not_the_balance_invoice"
    if inv.status != "paid":
        return f"ignored:status_{inv.status}"
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        now_refs = conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s",
                                (sid,)).fetchone()
        if now_refs["paid_at"]:
            return "duplicate:already_paid"
        _set_refs(conn, sid, paid_at=datetime.now(UTC), amount_paid_minor=inv.amount_paid,
                  invoice_status="paid")
        audit.append(conn, actor, "stripe.invoice_paid",
                     {"invoice_id": invoice_id, "amount_paid_minor": inv.amount_paid},
                     shipment_id=sid)
        if s["state"] != "FINALISED":
            audit.append(conn, actor, "stripe.invoice_paid_unexpected_state",
                         {"state": s["state"]}, shipment_id=sid)
            return f"recorded:paid_in_state_{s['state']}"
        _settle(conn, s, sid, actor, invoice_id)
    return "processed:settled"


def _settle(conn, s: dict, sid: str, actor: str, invoice_id: str) -> None:
    """FINALISED -> SETTLED plus exactly one billable usage row (identifier is the key)."""
    shipment_machine.fire(conn, sid, "invoice_paid", actor, {"invoice_id": invoice_id})
    conn.execute("INSERT INTO meter_events (identifier, meter, shipment_id, exporter_id)"
                 " VALUES (%s, 'shipments_settled', %s, %s) ON CONFLICT DO NOTHING",
                 (f"shipments_settled:{sid}", sid, s["exporter_id"]))
    paid = conn.execute("SELECT amount_paid_minor FROM stripe_refs WHERE shipment_id = %s",
                        (sid,)).fetchone()["amount_paid_minor"]
    _mail_both(conn, s, "settled", "Invoice paid",
               f"Invoice for shipment {sid} is paid ({money(paid or 0, s['currency'])}). "
               "The shipment is settled.")


# --- seller's adjustment (before the invoice is issued only) -----------------------------------

def seller_adjustment(conn, sid: str, user_id: str, amount_minor: int, reason: str) -> dict:
    """The exporter lowers the price before the invoice is issued (e.g. after the importer's
    formal query). A reduction only ever helps the importer; it changes the basis, so sign-offs
    made on the old amount no longer count. After issue nothing reduces the invoice."""
    reason = (reason or "").strip()
    if not 5 <= len(reason) <= 300:
        raise MoneyPathError(422, "give a reason (5 to 300 characters)")
    if not isinstance(amount_minor, int) or isinstance(amount_minor, bool) or amount_minor <= 0:
        raise MoneyPathError(422, "amount must be a positive whole number of cents")
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        if _party_of(conn, user_id, s) != "exporter":
            raise MoneyPathError(403, "only the exporter (the seller) can reduce the price")
        if s["state"] not in FINALISABLE:
            raise MoneyPathError(409, "the price can only be reduced before the invoice is "
                                 "issued (review window or manual review)")
        refs = _refs(conn, sid)
        if refs["finalising_at"] or refs["sent_at"]:
            raise MoneyPathError(409, "the invoice is already being issued")
        b = basis(conn, sid)
        if amount_minor > b["total_minor"]:
            raise MoneyPathError(409, f"at most {money(max(b['total_minor'], 0), s['currency'])} "
                                 "can be taken off")
        aid = new_id("sla")
        conn.execute("INSERT INTO seller_adjustments (id, shipment_id, amount_minor, reason,"
                     " created_by) VALUES (%s, %s, %s, %s, %s)",
                     (aid, sid, amount_minor, reason, user_id))
        from app.billing import negotiation       # open offers were made on the old amount
        negotiation.close_open(conn, sid, "outdated", None)
        audit.append(conn, f"user:{user_id}", "invoice.seller_adjustment",
                     {"seller_adjustment_id": aid, "amount_minor": amount_minor,
                      "reason": reason, "previous_total_minor": b["total_minor"]},
                     shipment_id=sid)
        _mail_both(conn, s, "seller_adjustment", "Price reduced before invoicing",
                   f"The exporter reduced the balance for shipment {sid} by "
                   f"{money(amount_minor, s['currency'])} before the invoice is issued.\n"
                   f"Reason: {reason}\nNew balance: "
                   f"{money(b['total_minor'] - amount_minor, s['currency'])}.")
    return {"seller_adjustment_id": aid, "total_minor": b["total_minor"] - amount_minor}


def review_hours_left(refs: dict) -> float | None:
    if not refs or refs["review_ends_at"] is None:
        return None
    return max(0.0, (refs["review_ends_at"] - datetime.now(UTC)) / timedelta(hours=1))
