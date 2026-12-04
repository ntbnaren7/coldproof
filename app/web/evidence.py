"""Shared evidence page (HANDOFF 14, rule 19): /e/{token}.

One unguessable link per shipment (secrets.token_urlsafe(32), stored in shipments.evidence_token).
It is what the Stripe invoice links to, so the importer's accounts team, an insurer or the
airline can see the proof without an account. Read-only, and everything on it is either
recomputed from the signed records on each visit or read from append-only tables.

What it shows: the shipment and lane, the verification (recomputed now, compared with the
stored final check), the temperature chart, legs, scans with their guardrail results, the
price outcome under the terms, the plain-words explanation (numbers-checked) or the facts.
It shows the invoiced balance once issued, but never payment records (Stripe ids, payment
links, card data), messages or offers between the parties, claim letters, photos (hashes only),
user names or e-mails.

Honest limit: the checker proves the log matches the logger key in the file. What ties that key
to the real logger is its fingerprint, which is also printed on the Stripe invoice (a record
ColdProof cannot rewrite after it is issued).

The full signed log can be downloaded with the logger public keys and the frozen terms, and
`verify.py` (standalone, needs only `cryptography`) re-checks every hash, signature and chain
link offline, so nobody has to trust ColdProof's own verdict.
"""

import json
import re
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app import audit, crypto
from app.canonical import canonical_hash
from app.verifier import service as verifier
from app.verifier.core import CHECKS

router = APIRouter()

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{40,64}")
VERIFY_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "verify_evidence.py"
HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
           "X-Robots-Tag": "noindex, nofollow"}
GUARD_NAMES = {
    "G1": "One-time code, fresh", "G2": "Code signed into the logger chain",
    "G3": "Server time", "G4": "Photo fingerprint signed", "G5": "Photo not reused",
    "G6": "Location at the verified place", "G7": "Matches the airline record",
    "G8": "Flight timing plausible", "G9": "Weather plausible", "G10": "Logger paired",
    "G11": "Both parties notified", "G12": "Ledger anchored", "G13": "Right party scanned",
    "G14": "Phone key registered",
}


_LEDGER: dict = {}


def _ledger(conn) -> dict:
    """The audit hash-chain check, at most every 30 s for anonymous visitors (it walks the
    whole ledger). Only ok / broken is shown, not platform-wide counts."""
    now = time.monotonic()
    if _LEDGER.get("at", -1e9) + 30 < now:
        c = audit.verify_chain(conn)
        _LEDGER.update(at=now, ok=c.ok, bad_seq=c.bad_seq)
    return {"ok": _LEDGER["ok"], "bad_seq": _LEDGER["bad_seq"]}


def _script_sha() -> str:
    import hashlib
    return hashlib.sha256(VERIFY_SCRIPT.read_bytes()).hexdigest()


def _conn():
    from app.web.routes import get_conn
    yield from get_conn()


def _shipment(conn, token: str) -> dict:
    if not TOKEN_RE.fullmatch(token or ""):
        raise HTTPException(404, "not found")
    s = conn.execute(
        "SELECT s.*, e.name AS exporter_name, i.name AS importer_name, l.origin_country,"
        " l.dest_country, l.product, t.canonical_hash AS terms_hash, t.body_json AS terms_body"
        " FROM shipments s JOIN exporters e ON e.id = s.exporter_id"
        " JOIN importers i ON i.id = s.importer_id LEFT JOIN lanes l ON l.id = s.lane_id"
        " LEFT JOIN terms t ON t.id = s.terms_id WHERE s.evidence_token = %s",
        (token,)).fetchone()
    if s is None:
        raise HTTPException(404, "not found")
    return s


def _scans(conn, sid: str, guards: list[dict]) -> list[dict]:
    out = []
    for c in conn.execute("SELECT * FROM checkpoints WHERE shipment_id = %s ORDER BY chain_seq",
                          (sid,)):
        mine = [g for g in guards if g.get("checkpoint_id") == c["id"]
                or (g["guardrail"] in ("G7", "G8") and g.get("kind") == c["kind"])]
        passed = sorted({g["guardrail"] for g in mine if g["result"] == "pass"},
                        key=lambda x: int(x[1:]))
        out.append({"c": c, "passed": passed,
                    "other": [g for g in mine if g["result"] != "pass"]})
    return out


@router.get("/e/{token}", response_class=HTMLResponse)
def page(request: Request, token: str, conn=Depends(_conn)):
    from app.ai import explainer
    from app.rules import service as rules_service
    from app.web.routes import render
    s = _shipment(conn, token)
    sid = s["id"]
    inp, _ = verifier.load_inputs(conn, sid)
    report = verifier.verify(inp)                 # recomputed from the signed bytes, every visit
    latest = verifier.latest(conn, sid)
    pricing = rules_service.summary(conn, sid)
    refs = conn.execute("SELECT invoice_id, invoice_total_minor, finalized_at, paid_at"
                        " FROM stripe_refs WHERE shipment_id = %s", (sid,)).fetchone()
    exp = explainer.latest(conn, sid) if pricing else None
    passing = exp["row"] if exp and exp["row"] and exp["row"]["numbers_check"] == "pass" else None
    readings = sum(1 for d in inp.devices for r in d.rows if r.type == "reading")
    scans = _scans(conn, sid, inp.guardrails)
    r = render(request, "evidence.html", s=s, report=report, checks=CHECKS, latest=latest,
               matches=bool(latest and latest["input_hash"] == report.input_hash),
               scans=scans, guard_names=GUARD_NAMES,
               facts=pricing["facts"] if pricing else None, refs=refs,
               explanation=exp, passing=passing, readings=readings,
               devices=[{"device_id": d.device_id, "status": d.status, "records": len(d.rows),
                         "fp": crypto.key_fingerprint(d.public_key_pem) if d.public_key_pem
                         else None} for d in inp.devices],
               script_sha256=_script_sha(),
               replay=any(sc["c"]["replay"] for sc in scans), terms_ok=terms_ok(s),
               ledger=_ledger(conn), token=token, me=None)
    r.headers.update(HEADERS)
    return r


@router.get("/e/{token}/data.json")
def data(token: str, conn=Depends(_conn)):
    """Chart data for this page (same shape as the console's evidence API)."""
    from app.api import evidence
    s = _shipment(conn, token)
    return JSONResponse(evidence(s["id"], conn), headers=HEADERS)


@router.get("/e/{token}/records.json")
def records(token: str, conn=Depends(_conn)):
    """The signed log exactly as stored, the logger public keys and the frozen terms."""
    s = _shipment(conn, token)
    sid = s["id"]
    devices = []
    for d in conn.execute("SELECT sd.device_id, sd.position, d.public_key_pem"
                          " FROM shipment_devices sd JOIN devices d ON d.id = sd.device_id"
                          " WHERE sd.shipment_id = %s ORDER BY sd.position", (sid,)):
        envs = [json.loads(bytes(r["raw_bytes"])) for r in conn.execute(
            "SELECT raw_bytes FROM readings WHERE shipment_id = %s AND device_id = %s"
            " ORDER BY seq", (sid, d["device_id"]))]
        devices.append({"device_id": d["device_id"], "position": d["position"],
                        "public_key_pem": d["public_key_pem"],
                        "key_fingerprint": crypto.key_fingerprint(d["public_key_pem"]),
                        "envelopes": envs})
    body = {
        "format": "coldproof-evidence-1",
        "shipment_id": sid,
        "terms": {"canonical_hash": s["terms_hash"], "body": s["terms_body"]},
        "scans": [{"kind": c["kind"], "device_id": c["device_id"],
                   "challenge_code": c["challenge_code"],
                   "chain_seq": c["chain_seq"], "chain_head": c["chain_head"],
                   "server_received_at": c["server_received_at"].isoformat(),
                   "photo_sha256": c["photo_sha256"], "replay": c["replay"]}
                  for c in conn.execute("SELECT * FROM checkpoints WHERE shipment_id = %s"
                                        " ORDER BY chain_seq", (sid,))],
        "devices": devices,
        "coldproof_findings": _findings(conn, sid),
        "how_to_verify": "python verify.py records.json  (needs: pip install cryptography)",
    }
    return JSONResponse(body, headers={
        **HEADERS, "Content-Disposition": f'attachment; filename="{sid}-records.json"'})


def _findings(conn, sid: str) -> dict:
    """ColdProof's own recorded verdict, for the checker to report. Some checks need data that
    is not in this file (photo reuse across shipments, location against the airport, the
    airline's record), so a third party cannot redo them; the checker shows them and only ever
    lets them make its result stricter, since this part is not signed."""
    v = verifier.latest(conn, sid)
    if v is None:
        return {"verdict": None, "held": []}
    held = [] if v["verdict"] == "pass" else [
        {"check": str(f.get("check")), "detail": str(f.get("detail"))[:300]}
        for f in (v["failures_json"] or [])][:50]
    return {"verdict": v["verdict"], "at": v["at"].isoformat(), "held": held}


@router.get("/e/{token}/verify.py")
def verify_script(token: str, conn=Depends(_conn)):
    _shipment(conn, token)
    return Response(VERIFY_SCRIPT.read_text(), media_type="text/x-python", headers={
        **HEADERS, "Content-Disposition": 'attachment; filename="verify.py"'})


def terms_ok(s: dict) -> bool:
    return bool(s["terms_body"]) and canonical_hash(s["terms_body"]) == s["terms_hash"]
