"""Negotiated settlement before the invoice is issued (step 9b).

When the shipment is in MANUAL_REVIEW (guardrails flagged the evidence, or a party raised a
formal query), the two parties can settle the balance themselves:

  offer    either party proposes the balance due, with a reason, optionally tagged
           "possible airline claim". A new offer counters (closes) the one before it.
  accept   the OTHER party accepts the open offer at exactly the amount and basis shown.
           The reduction becomes one "agreed settlement" invoice line (seller_adjustments with
           offer_id) and both sign-offs are recorded on the new basis: the proposer consented
           by making the offer, the acceptor by accepting it. The invoice is then issued
           through finalise() like any other sign-off.
  withdraw the proposer takes back their open offer.
  message  a short thread next to the evidence; never changes money.

Trust rules: offers only before issue; 0 <= balance <= the current balance (a negotiation never
charges the importer more than the contract); the evidence record and guardrail flags are never
changed; every offer, outcome and message is append-only and in the audit ledger; nothing is
billed until both have agreed to one exact amount.
"""

from typing import Any

from app import audit
from app.billing import finalise as F
from app.billing.money_path import MoneyPathError, _refs, _shipment
from app.canonical import canonical_hash
from app.ids import new_id

OPEN_STATES = ("IN_REVIEW_WINDOW", "MANUAL_REVIEW")


def _validate(balance_minor: Any, reason: str) -> str:
    reason = (reason or "").strip()
    if not 5 <= len(reason) <= 280:
        raise MoneyPathError(422, "give a reason (5 to 280 characters)")
    if not isinstance(balance_minor, int) or isinstance(balance_minor, bool) or balance_minor < 0:
        raise MoneyPathError(422, "the balance must be a whole number of cents, 0 or more")
    return reason


def _not_issuing(conn, sid: str) -> None:
    refs = _refs(conn, sid)
    if refs["finalising_at"] or refs["sent_at"]:
        raise MoneyPathError(409, "the invoice is already being issued; the amount is locked")


def open_offer(conn, sid: str) -> dict | None:
    return conn.execute(
        "SELECT o.* FROM settlement_offers o LEFT JOIN settlement_offer_outcomes x"
        " ON x.offer_id = o.id WHERE o.shipment_id = %s AND x.offer_id IS NULL"
        " ORDER BY o.created_at DESC, o.id DESC LIMIT 1", (sid,)).fetchone()


def _close(conn, offer_id: str, sid: str, outcome: str, user_id: str | None) -> None:
    conn.execute("INSERT INTO settlement_offer_outcomes (offer_id, shipment_id, outcome, user_id)"
                 " VALUES (%s, %s, %s, %s)", (offer_id, sid, outcome, user_id))


def close_open(conn, sid: str, outcome: str, user_id: str | None) -> None:
    """Close every open offer (caller holds the shipment row lock)."""
    for o in conn.execute(
            "SELECT o.id FROM settlement_offers o LEFT JOIN settlement_offer_outcomes x"
            " ON x.offer_id = o.id WHERE o.shipment_id = %s AND x.offer_id IS NULL",
            (sid,)).fetchall():
        _close(conn, o["id"], sid, outcome, user_id)


def _insert_offer(conn, s: dict, party: str, user_id: str, balance_minor: int, reason: str,
                  airline_claim: bool, query_id: str | None = None) -> dict:
    """Caller holds the shipment row lock and has checked state and party."""
    sid = s["id"]
    b = F.basis(conn, sid)
    if b["total_minor"] < 0:
        raise MoneyPathError(409, "the deposit is larger than the adjusted total: settle the "
                             "difference outside this invoice")
    if balance_minor > b["total_minor"]:
        raise MoneyPathError(409, "an offer cannot be above the current balance of "
                             f"{F.money(b['total_minor'], s['currency'])}")
    prior = open_offer(conn, sid)
    if prior is not None:
        _close(conn, prior["id"], sid, "countered" if prior["party"] != party else "withdrawn",
               user_id)
    oid = new_id("off")
    conn.execute(
        "INSERT INTO settlement_offers (id, shipment_id, party, user_id, balance_minor,"
        " base_total_minor, basis_hash, reason, airline_claim, query_id)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (oid, sid, party, user_id, balance_minor, b["total_minor"], b["hash"], reason,
         bool(airline_claim), query_id))
    audit.append(conn, f"user:{user_id}", "settlement.offer", {
        "offer_id": oid, "party": party, "balance_minor": balance_minor,
        "base_total_minor": b["total_minor"], "basis_hash": b["hash"],
        "airline_claim": bool(airline_claim), "counters": prior["id"] if prior else None,
        "reason_hash": canonical_hash({"reason": reason})}, shipment_id=sid)
    other = "importer" if party == "exporter" else "exporter"
    F._mail_both(conn, s, "settlement_offer", f"Settlement offer from the {party}",
                 f"The {party} proposes a balance of {F.money(balance_minor, s['currency'])} "
                 f"(currently {F.money(b['total_minor'], s['currency'])}) for shipment {sid}."
                 f"\nReason: {reason}\nThe {other} can accept it or make a counter-offer.")
    return {"offer_id": oid, "party": party, "balance_minor": balance_minor,
            "base_total_minor": b["total_minor"]}


def make_offer(conn, sid: str, user_id: str, balance_minor: int, reason: str,
               airline_claim: bool = False) -> dict:
    reason = _validate(balance_minor, reason)
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        party = F._party_of(conn, user_id, s)
        if s["state"] != "MANUAL_REVIEW":
            raise MoneyPathError(409, "offers are made in manual review; in the review window, "
                                 f"raise a formal query first (state {s['state']})")
        _not_issuing(conn, sid)
        return _insert_offer(conn, s, party, user_id, balance_minor, reason, airline_claim)


def accept(conn, sid: str, user_id: str, offer_id: str, balance_seen: int,
           basis_hash_seen: str) -> dict:
    """The other party accepts the open offer. Returns both_signed (always True on success)."""
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        party = F._party_of(conn, user_id, s)
        done = conn.execute(
            "SELECT o.* FROM settlement_offers o JOIN settlement_offer_outcomes x"
            " ON x.offer_id = o.id WHERE o.id = %s AND o.shipment_id = %s"
            " AND x.outcome = 'accepted'", (offer_id, sid)).fetchone()
        if done is not None and done["party"] != party:
            # Double click: already accepted by this side. Report success and let the caller
            # (re)issue, which is idempotent, instead of an error after a success.
            return {"offer_id": done["id"], "balance_minor": done["balance_minor"],
                    "both_signed": True, "already": True}
        if s["state"] != "MANUAL_REVIEW":
            raise MoneyPathError(409, f"nothing to accept in state {s['state']}")
        _not_issuing(conn, sid)
        o = open_offer(conn, sid)
        if o is None or o["id"] != offer_id:
            raise MoneyPathError(409, "that offer is no longer open; reload to see the latest")
        if o["party"] == party:
            raise MoneyPathError(409, "you cannot accept your own offer")
        b = F.basis(conn, sid)
        if o["basis_hash"] != b["hash"]:
            _close(conn, o["id"], sid, "outdated", None)
            raise_after = MoneyPathError(409, "the invoice changed after this offer was made; "
                                         "it no longer applies. Make a new offer.")
        elif balance_seen != o["balance_minor"] or basis_hash_seen != b["hash"]:
            raise MoneyPathError(409, "the offer changed since you viewed it; reload and review")
        else:
            raise_after = None
        if raise_after is None:
            reduction = b["total_minor"] - o["balance_minor"]
            if reduction > 0:
                conn.execute(
                    "INSERT INTO seller_adjustments (id, shipment_id, amount_minor, reason,"
                    " created_by, offer_id) VALUES (%s, %s, %s, %s, %s, %s)",
                    (new_id("sla"), sid, reduction, f"Agreed settlement: {o['reason']}"[:300],
                     user_id, o["id"]))
            nb = F.basis(conn, sid)
            if nb["total_minor"] != o["balance_minor"]:          # never sign a different number
                raise MoneyPathError(409, "the agreed amount could not be applied exactly")
            signed = F.signoffs(conn, sid, nb["hash"])
            for p, uid, how in ((o["party"], o["user_id"], "made"),
                                (party, user_id, "accepted")):
                if p not in signed:
                    conn.execute(
                        "INSERT INTO review_signoffs (id, shipment_id, party, user_id,"
                        " amount_seen_minor, basis_hash, note) VALUES (%s, %s, %s, %s, %s, %s,"
                        " %s)", (new_id("sgn"), sid, p, uid, nb["total_minor"], nb["hash"],
                                 f"{how} settlement offer {o['id']}"))
            _close(conn, o["id"], sid, "accepted", user_id)
            audit.append(conn, f"user:{user_id}", "settlement.offer_accepted", {
                "offer_id": o["id"], "party": party, "balance_minor": o["balance_minor"],
                "reduction_minor": reduction, "basis_hash": nb["hash"]}, shipment_id=sid)
            F._mail_both(conn, s, "settlement_agreed", "Settlement agreed",
                         f"The {party} accepted the {o['party']}'s offer for shipment {sid}: "
                         f"balance {F.money(o['balance_minor'], s['currency'])}. The invoice "
                         "is issued at this amount.")
    if raise_after is not None:
        raise raise_after          # the 'outdated' outcome above is committed first
    return {"offer_id": o["id"], "balance_minor": o["balance_minor"], "both_signed": True}


def withdraw(conn, sid: str, user_id: str, offer_id: str) -> dict:
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        party = F._party_of(conn, user_id, s)
        if s["state"] != "MANUAL_REVIEW":
            raise MoneyPathError(409, f"nothing to withdraw in state {s['state']}")
        o = open_offer(conn, sid)
        if o is None or o["id"] != offer_id:
            raise MoneyPathError(409, "that offer is no longer open")
        if o["party"] != party:
            raise MoneyPathError(403, "only the party who made the offer can withdraw it")
        _close(conn, o["id"], sid, "withdrawn", user_id)
        audit.append(conn, f"user:{user_id}", "settlement.offer_withdrawn",
                     {"offer_id": o["id"], "party": party}, shipment_id=sid)
    return {"offer_id": o["id"], "outcome": "withdrawn"}


def post_message(conn, sid: str, user_id: str, body: str) -> dict:
    body = (body or "").strip()
    if not 1 <= len(body) <= 2000:
        raise MoneyPathError(422, "a message is 1 to 2000 characters")
    with conn.transaction():
        s = _shipment(conn, sid, lock=True)
        party = F._party_of(conn, user_id, s)
        if s["state"] not in OPEN_STATES:
            raise MoneyPathError(409, "messages are for settling the amount before the invoice "
                                 f"is issued (state {s['state']})")
        _not_issuing(conn, sid)
        mid = new_id("smg")
        conn.execute("INSERT INTO settlement_messages (id, shipment_id, party, user_id, body)"
                     " VALUES (%s, %s, %s, %s, %s)", (mid, sid, party, user_id, body))
        audit.append(conn, f"user:{user_id}", "settlement.message",
                     {"message_id": mid, "party": party,
                      "body_hash": canonical_hash({"body": body})}, shipment_id=sid)
    return {"message_id": mid, "party": party}


def view(conn, sid: str) -> dict:
    """Offers (newest first, with outcome), the open one, messages, and the claim tag."""
    offers = conn.execute(
        "SELECT o.*, x.outcome, x.created_at AS closed_at FROM settlement_offers o"
        " LEFT JOIN settlement_offer_outcomes x ON x.offer_id = o.id"
        " WHERE o.shipment_id = %s ORDER BY o.created_at DESC, o.id DESC", (sid,)).fetchall()
    messages = conn.execute("SELECT * FROM settlement_messages WHERE shipment_id = %s"
                            " ORDER BY created_at, id", (sid,)).fetchall()
    tagged = any(o["airline_claim"] for o in offers) or conn.execute(
        "SELECT 1 FROM review_queries WHERE shipment_id = %s AND airline_claim LIMIT 1",
        (sid,)).fetchone() is not None
    return {"offers": offers, "open": next((o for o in offers if o["outcome"] is None), None),
            "messages": messages, "airline_claim": tagged}
