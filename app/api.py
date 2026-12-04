"""JSON API for loggers, pairing and verification (HANDOFF 14).

Auth until role sign-in (step 7): device registration, pairing and verify sit behind the
portal password like every page. /ingest/readings is open on purpose: a logger authenticates
with its signatures, and only records signed by a registered, active key paired to the shipment
are ever stored.
"""

from collections.abc import Iterator
from typing import Any, Literal

import psycopg
import stripe
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import auth, db
from app.billing import finalise, money_path, negotiation, platform, stripe_client
from app.webhooks import stripe_hooks
from app.ingest import readings as ingest_mod
from app.rules import service as rules
from app.state_machine import TransitionError
from app.verifier import service as verifier

router = APIRouter()


def get_conn() -> Iterator[psycopg.Connection]:
    with db.connect() as conn:
        yield conn


def _err(e: ingest_mod.IngestError) -> JSONResponse:
    body: dict[str, Any] = {"detail": e.message}
    if e.problems:
        body["problems"] = e.problems
    return JSONResponse(body, status_code=e.status)


class DeviceIn(BaseModel):
    device_id: str = Field(max_length=64)
    public_key_pem: str = Field(max_length=4096)


class RevokeIn(BaseModel):
    reason: str = Field(min_length=1, max_length=200)


class PairIn(BaseModel):
    device_id: str = Field(max_length=64)
    position: Literal["core", "top"] = "core"


class IngestIn(BaseModel):
    device_id: str = Field(max_length=64)
    shipment_id: str = Field(max_length=64)
    envelopes: list[Any] = Field(max_length=ingest_mod.MAX_BATCH)


@router.post("/devices", status_code=201)
def register_device(body: DeviceIn, user=Depends(auth.require_party("admin")),
                    conn=Depends(get_conn)):
    try:
        row, created = ingest_mod.register_device(conn, body.device_id, body.public_key_pem,
                                                  actor=f"user:{user['id']}")
    except ingest_mod.IngestError as e:
        return _err(e)
    conn.commit()
    return JSONResponse({"device_id": row["id"], "status": row["status"], "created": created},
                        status_code=201 if created else 200)


@router.post("/devices/{device_id}/revoke")
def revoke_device(device_id: str, body: RevokeIn, user=Depends(auth.require_party("admin")),
                  conn=Depends(get_conn)):
    try:
        row = ingest_mod.revoke_device(conn, device_id, f"user:{user['id']}", body.reason)
    except ingest_mod.IngestError as e:
        return _err(e)
    conn.commit()
    return {"device_id": row["id"], "status": row["status"]}


@router.post("/shipments/{shipment_id}/devices", status_code=201)
def pair_device(shipment_id: str, body: PairIn, user=Depends(auth.require_user),
                conn=Depends(get_conn)):
    # Only this shipment's exporter (or an admin) may pair a logger: otherwise anyone could pair
    # their own key and sign scan codes with it (G2).
    s = conn.execute("SELECT exporter_id FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None:
        raise HTTPException(404, "shipment not found")
    if user["party"] != "admin" and not (user["party"] == "exporter"
                                         and user["org_id"] == s["exporter_id"]):
        raise HTTPException(403, "only the shipment's exporter can pair a logger")
    try:
        row = ingest_mod.pair_device(conn, shipment_id, body.device_id, body.position,
                                     actor=f"user:{user['id']}")
    except ingest_mod.IngestError as e:
        return _err(e)
    conn.commit()
    return {"shipment_id": row["shipment_id"], "device_id": row["device_id"],
            "position": row["position"]}


@router.post("/ingest/readings")
def ingest_readings(body: IngestIn, conn=Depends(get_conn)):
    try:
        res = ingest_mod.ingest(conn, body.shipment_id, body.device_id, body.envelopes)
    except ingest_mod.IngestError as e:
        conn.commit()       # keep the rejection record
        return _err(e)
    conn.commit()
    return res.as_dict()


@router.post("/shipments/{shipment_id}/verify")
def verify_shipment(shipment_id: str, user=Depends(auth.require_party("admin")),
                    conn=Depends(get_conn)):
    """Verifier -> rules (HANDOFF 14). Rules run only after a final pass. Admin / job only."""
    try:
        report, vid = verifier.run(conn, shipment_id, actor=f"user:{user['id']}")
    except verifier.NotFound:
        raise HTTPException(404, "shipment not found") from None
    conn.commit()
    out: dict[str, Any] = {"verification_id": vid, **report.as_dict(), "rules": None}
    if vid and report.verdict == "pass":
        out["rules"] = _apply_rules(conn, shipment_id)
    return out


def _apply_rules(conn, shipment_id: str) -> dict[str, Any]:
    try:
        adj, created = rules.run(conn, shipment_id, actor="job:rules")
    except rules.RulesRefused as e:
        return {"applied": False, "reason": str(e)}
    except TransitionError as e:
        conn.rollback()
        return {"applied": False, "reason": f"state change refused: {e}"}
    conn.commit()
    return {"applied": True, "created": created, "adjustment_id": adj["id"],
            "facts": adj["explanation_facts_json"]}


@router.post("/shipments/{shipment_id}/rules")
def apply_rules(shipment_id: str, user=Depends(auth.require_party("admin")),
                conn=Depends(get_conn)):
    # Normally called by /verify after a pass.
    try:
        r = _apply_rules(conn, shipment_id)
    except verifier.NotFound:
        raise HTTPException(404, "shipment not found") from None
    if not r["applied"]:
        return JSONResponse(r, status_code=409)
    return r


@router.get("/api/shipments/{shipment_id}/evidence")
def evidence(shipment_id: str, conn=Depends(get_conn)) -> dict:
    """Chart data + a preview verification. Everything here comes from stored signed records."""
    try:
        inp, s = verifier.load_inputs(conn, shipment_id)
    except verifier.NotFound:
        raise HTTPException(404, "shipment not found") from None
    report = verifier.verify(inp)
    terms = s["terms_body"] or {}
    rng = terms.get("range_mC") if isinstance(terms.get("range_mC"), dict) else None
    devices = []
    for d in inp.devices:
        rows = sorted(d.rows, key=lambda r: r.seq)
        devices.append({
            "device_id": d.device_id, "position": d.position, "status": d.status,
            "readings": [[r.ts, r.temp_mc, r.seq] for r in rows if r.type == "reading"],
            "checkpoints": [{"ts": r.ts, "seq": r.seq, "code": r.challenge_code}
                            for r in rows if r.type == "checkpoint"],
        })
    return {
        "shipment_id": shipment_id,
        "range_mC": rng,
        "interval_s": inp.config.interval_s,
        "devices": devices,
        "scans": [{"kind": sc.kind, "logger_ts": sc.logger_ts, "device_id": sc.device_id}
                  for sc in inp.scans],
        "report": report.as_dict(),
    }


# --- money path (step 6) ---------------------------------------------------------------------
# The signed-in user acts; money_path checks they are this shipment's exporter / importer.

def exporter_client(conn, shipment_id: str):
    """Stripe client for the shipment's exporter (patched in tests; never a live key)."""
    s = conn.execute("SELECT exporter_id FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None:
        raise money_path.MoneyPathError(404, "shipment not found")
    return stripe_client.client_for_exporter(conn, s["exporter_id"])


def _money(fn):
    try:
        return fn()
    except money_path.MoneyPathError as e:
        return JSONResponse({"detail": e.message}, status_code=e.status)
    except stripe_client.StripeConfigError as e:
        return JSONResponse({"detail": f"Stripe not configured: {e}"}, status_code=503)
    except stripe.StripeError as e:
        conn_note = e.request_id or ""
        return JSONResponse({"detail": f"Stripe: {e.user_message or type(e).__name__}",
                             "request_id": conn_note}, status_code=502)


class AcceptIn(BaseModel):
    terms_hash: str = Field(min_length=64, max_length=64)


@router.post("/shipments/{shipment_id}/terms")
def freeze_terms(shipment_id: str, body: dict[str, Any], user=Depends(auth.require_user),
                 conn=Depends(get_conn)):
    def go():
        r = money_path.freeze_terms(conn, shipment_id, body, user["id"])
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/quote")
def create_quote(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    def go():
        r = money_path.create_quote(conn, exporter_client(conn, shipment_id), shipment_id,
                                    user["id"])
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/accept")
def accept_terms(shipment_id: str, body: AcceptIn, user=Depends(auth.require_user),
                 conn=Depends(get_conn)):
    def go():
        r = money_path.accept(conn, exporter_client(conn, shipment_id), shipment_id,
                              user["id"], body.terms_hash)
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/deposit")
def deposit(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    def go():
        r = money_path.deposit_session(conn, exporter_client(conn, shipment_id), shipment_id,
                                       user["id"])
        conn.commit()
        return r
    return _money(go)


@router.post("/webhooks/stripe/exporter")
async def stripe_webhook_exporter(request: Request):
    payload = await request.body()                 # raw bytes: signature first (rule 18)
    try:
        secret = stripe_client.webhook_secret("exporter")
        event = stripe_hooks.verify_and_parse(payload, request.headers.get("stripe-signature"),
                                              secret)
    except stripe_client.StripeConfigError:
        return JSONResponse({"detail": "webhook not configured"}, status_code=503)
    except stripe_hooks.BadSignature:
        return JSONResponse({"detail": "bad signature"}, status_code=400)
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_process_exporter_event, event)


def _process_exporter_event(event: dict) -> Any:
    """Blocking DB + Stripe work, run in a worker thread (never on the event loop)."""
    with db.connect() as conn:
        try:
            outcome = stripe_hooks.handle(conn, event, "exporter",
                                          lambda sid: exporter_client(conn, sid))
        except money_path.MoneyPathError as e:
            conn.rollback()
            # 4xx-type problems will not fix themselves on retry: record and acknowledge.
            outcome = f"error:{e.message}"[:100]
            obj = (event.get("data") or {}).get("object") or {}
            conn.execute(
                "INSERT INTO stripe_events (event_id, account, type, object_id, outcome)"
                " VALUES (%s, 'exporter', %s, %s, %s) ON CONFLICT DO NOTHING",
                (str(event.get("id"))[:255], str(event.get("type"))[:100],
                 str(obj.get("id", ""))[:255], outcome))
            conn.commit()
            return JSONResponse({"outcome": outcome}, status_code=200)
        if outcome == "processed:settled":
            send_meters(conn)
    return {"outcome": outcome}


def platform_client():
    """Our own Stripe account (patched in tests)."""
    return stripe_client.platform_client()


def send_meters(conn) -> list:
    """After commit: push pending usage rows to our account. Never fails the caller."""
    try:
        return platform.send_pending(conn, platform_client())
    except stripe_client.StripeConfigError:
        return []


# --- finalise / settle (step 8) -------------------------------------------------------------

class QueryIn(BaseModel):
    reason: str = Field(min_length=5, max_length=2000)
    proposed_balance_minor: int | None = Field(default=None, ge=0)
    airline_claim: bool = False


class OfferIn(BaseModel):
    balance_minor: int = Field(ge=0)
    reason: str = Field(min_length=5, max_length=280)
    airline_claim: bool = False


class AcceptOfferIn(BaseModel):
    balance_minor: int = Field(ge=0)
    basis_hash: str = Field(min_length=64, max_length=64)


class MessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=2000)


class SignOffIn(BaseModel):
    basis_hash: str = Field(min_length=64, max_length=64)
    amount_minor: int = Field(ge=0)
    note: str | None = Field(default=None, max_length=2000)


class SellerAdjIn(BaseModel):
    amount_minor: int = Field(gt=0)
    reason: str = Field(min_length=5, max_length=300)


@router.get("/api/shipments/{shipment_id}/invoice")
def invoice_basis(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    """What the invoice will say (and the hash a party signs off on). Parties + admin only."""
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None or (user["party"] != "admin" and user["org_id"] not in
                     (s["exporter_id"], s["importer_id"])):
        raise HTTPException(404, "shipment not found")
    def go():
        b = finalise.basis(conn, shipment_id)
        return {k: v for k, v in b.items() if k != "adjustment"}
    return _money(go)


@router.post("/shipments/{shipment_id}/finalise")
def finalise_now(shipment_id: str, end_window_now: bool = False,
                 user=Depends(auth.require_party("admin")), conn=Depends(get_conn)):
    """Admin: finalise when the window has ended, or end it now (demo shortcut, audited)."""
    def go():
        r = finalise.finalise(conn, exporter_client(conn, shipment_id), shipment_id,
                              f"user:{user['id']}", end_window_now=end_window_now)
        conn.commit()
        return r
    return _money(go)


@router.post("/admin/finalise-due")
def finalise_due(user=Depends(auth.require_party("admin")), conn=Depends(get_conn)):
    return {"results": finalise.finalise_due(conn, lambda sid: exporter_client(conn, sid),
                                             actor=f"user:{user['id']}")}


@router.post("/shipments/{shipment_id}/query")
def formal_query(shipment_id: str, body: QueryIn, user=Depends(auth.require_user),
                 conn=Depends(get_conn)):
    def go():
        r = finalise.raise_query(conn, shipment_id, user["id"], body.reason,
                                 proposed_balance_minor=body.proposed_balance_minor,
                                 airline_claim=body.airline_claim)
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/signoff")
def sign_off(shipment_id: str, body: SignOffIn, user=Depends(auth.require_user),
             conn=Depends(get_conn)):
    def go():
        r = finalise.sign_off(conn, shipment_id, user["id"], body.basis_hash, body.amount_minor,
                              body.note)
        conn.commit()
        if r["both_signed"]:              # the second signature finalises at once
            r["invoice"] = finalise.finalise(conn, exporter_client(conn, shipment_id),
                                             shipment_id, f"user:{user['id']}")
            conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/seller-adjustments")
def seller_adjustment(shipment_id: str, body: SellerAdjIn, user=Depends(auth.require_user),
                      conn=Depends(get_conn)):
    """Before the invoice is issued only: the exporter reduces the price (no credit notes)."""
    def go():
        r = finalise.seller_adjustment(conn, shipment_id, user["id"], body.amount_minor,
                                       body.reason)
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/documents")
async def upload_document(shipment_id: str, file: UploadFile = File(...),
                          user=Depends(auth.require_user), conn=Depends(get_conn)):
    """Exporter: a PO / spec / e-mail for the terms drafter. Text extracted and hashed."""
    from app.ai import drafter
    data = await file.read(drafter.MAX_BYTES + 1)
    try:
        r = drafter.upload(conn, shipment_id, user["id"], file.filename or "document.txt", data)
        conn.commit()
        return r
    except drafter.DraftError as e:
        conn.rollback()
        return JSONResponse({"detail": e.message}, status_code=e.status)


@router.post("/shipments/{shipment_id}/terms/draft")
def draft_terms(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    """Exporter: run the drafter + validator. Never creates terms (the exporter freezes them)."""
    from app.ai import drafter
    try:
        r = drafter.draft(conn, shipment_id, user["id"])
        conn.commit()
        return r
    except drafter.DraftError as e:
        conn.rollback()
        return JSONResponse({"detail": e.message}, status_code=e.status)


@router.get("/api/shipments/{shipment_id}/terms/proposal")
def terms_proposal(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    """The latest proposal: the exporter and admin only (the documents are the exporter's)."""
    from app.ai import drafter
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None or not (user["party"] == "admin" or (user["party"] == "exporter" and
                                                       user["org_id"] == s["exporter_id"])):
        raise HTTPException(404, "shipment not found")
    p = drafter.latest(conn, shipment_id)
    if p is None:
        raise HTTPException(404, "no proposal yet")
    return {"id": p["id"], "status": p["status"], "model": p["model"],
            "prompt_version": p["prompt_version"], "result": p["validator_result_json"],
            "form": drafter.form_values(p), "schedule": drafter.schedule(p)}


@router.get("/api/shipments/{shipment_id}/settlement")
def settlement_view(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    """Offers, outcomes and messages. Parties + admin only."""
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None or (user["party"] != "admin" and user["org_id"] not in
                     (s["exporter_id"], s["importer_id"])):
        raise HTTPException(404, "shipment not found")
    return negotiation.view(conn, shipment_id)


@router.post("/shipments/{shipment_id}/offers")
def make_offer(shipment_id: str, body: OfferIn, user=Depends(auth.require_user),
               conn=Depends(get_conn)):
    def go():
        r = negotiation.make_offer(conn, shipment_id, user["id"], body.balance_minor,
                                   body.reason, body.airline_claim)
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/offers/{offer_id}/accept")
def accept_offer(shipment_id: str, offer_id: str, body: AcceptOfferIn,
                 user=Depends(auth.require_user), conn=Depends(get_conn)):
    """Accepting = both sign-offs on that exact amount; the invoice is issued at once."""
    def go():
        try:
            r = negotiation.accept(conn, shipment_id, user["id"], offer_id, body.balance_minor,
                                   body.basis_hash)
        finally:
            conn.commit()                      # keeps an 'outdated' outcome if one was recorded
        r["invoice"] = finalise.finalise(conn, exporter_client(conn, shipment_id), shipment_id,
                                         f"user:{user['id']}")
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/offers/{offer_id}/withdraw")
def withdraw_offer(shipment_id: str, offer_id: str, user=Depends(auth.require_user),
                   conn=Depends(get_conn)):
    def go():
        r = negotiation.withdraw(conn, shipment_id, user["id"], offer_id)
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/messages")
def post_message(shipment_id: str, body: MessageIn, user=Depends(auth.require_user),
                 conn=Depends(get_conn)):
    def go():
        r = negotiation.post_message(conn, shipment_id, user["id"], body.body)
        conn.commit()
        return r
    return _money(go)


@router.post("/shipments/{shipment_id}/issue")
def issue_after_signoff(shipment_id: str, user=Depends(auth.require_user),
                        conn=Depends(get_conn)):
    """Retry issuing once both parties have signed (e.g. Stripe was briefly unreachable).
    Either party or an admin; finalise() itself refuses unless both sign-offs are on the
    current amount."""
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None or (user["party"] != "admin" and user["org_id"] not in
                     (s["exporter_id"], s["importer_id"])):
        raise HTTPException(404, "shipment not found")
    if s["state"] != "MANUAL_REVIEW":
        return JSONResponse({"detail": "only for a signed-off manual review"}, status_code=409)

    def go():
        r = finalise.finalise(conn, exporter_client(conn, shipment_id), shipment_id,
                              f"user:{user['id']}")
        conn.commit()
        return r
    return _money(go)


def _party_or_admin(conn, user: dict, sid: str) -> dict:
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None or (user["party"] != "admin" and user["org_id"] not in
                     (s["exporter_id"], s["importer_id"])):
        raise HTTPException(404, "shipment not found")
    return s


@router.post("/shipments/{shipment_id}/explain")
def explain(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    """Plain-language explanation from the verified facts (numbers-checked; cached)."""
    from app.ai import explainer
    _party_or_admin(conn, user, shipment_id)
    r = explainer.explain(conn, shipment_id, f"user:{user['id']}")
    conn.commit()
    return r


@router.get("/api/shipments/{shipment_id}/explanation")
def explanation(shipment_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    from app.ai import explainer
    _party_or_admin(conn, user, shipment_id)
    cur = explainer.latest(conn, shipment_id)
    if cur is None:
        raise HTTPException(404, "no settlement facts yet")
    row = cur["row"]
    ok = row is not None and row["numbers_check"] == "pass"
    return {"numbers_check": row["numbers_check"] if row else None,
            "legs": row["legs_json"] if ok else None, "summary": row["summary"] if ok else None,
            "facts_sheet": cur["sheet"], "failure": row["failure"] if row else None}


def _claim(fn):
    from app.claims import agent
    try:
        return fn()
    except agent.ClaimError as e:
        conn_err = JSONResponse({"detail": e.message}, status_code=e.status)
        return conn_err


class ClaimSendIn(BaseModel):
    to_email: str = Field(min_length=5, max_length=254)
    subject: str = Field(min_length=5, max_length=200)
    body: str = Field(min_length=20, max_length=8000)


@router.post("/claims/{claim_id}/draft")
def claim_draft(claim_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    """Evidence pack (code) + letter (AI, numbers-checked; template fallback) -> DRAFTED."""
    from app.claims import agent

    def go():
        try:
            r = agent.draft(conn, claim_id, user["id"])
        except agent.ClaimError:
            conn.rollback()
            raise
        conn.commit()
        return r
    return _claim(go)


@router.post("/claims/{claim_id}/send")
def claim_send(claim_id: str, body: ClaimSendIn, user=Depends(auth.require_user),
               conn=Depends(get_conn)):
    """A person (the party bearing the leg) sends the reviewed letter + pack -> SENT + meter."""
    from app.claims import agent

    def go():
        try:
            r = agent.send(conn, claim_id, user["id"], body.to_email, body.subject, body.body)
        except agent.ClaimError:
            conn.rollback()
            raise
        conn.commit()
        send_meters(conn)
        return r
    return _claim(go)


@router.get("/claims/{claim_id}/pack.pdf")
def claim_pack(claim_id: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    from fastapi.responses import Response
    from app.claims import agent

    def go():
        pdf, sha = agent.pack(conn, claim_id, user["id"])
        return Response(pdf, media_type="application/pdf", headers={
            "Content-Disposition": f'inline; filename="coldproof-claim-{claim_id}.pdf"',
            "X-Content-SHA256": sha, "Cache-Control": "private, no-store"})
    return _claim(go)


@router.post("/admin/claims/expire-due")
def claims_expire_due(user=Depends(auth.require_party("admin")), conn=Depends(get_conn)):
    from app.claims import agent
    r = agent.expire_due(conn, f"user:{user['id']}")
    conn.commit()
    return {"expired": r}


@router.post("/admin/meters/send")
def meters_send(user=Depends(auth.require_party("admin")), conn=Depends(get_conn)):
    return {"results": send_meters(conn)}
