"""Sign-in, scan API and pages (HANDOFF 9.3, 14)."""

import re
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app import auth
from app.api import get_conn
from app.config import settings
from app.scans import service
from app.web.routes import render

router = APIRouter()


def _err(e: service.ScanRejected) -> JSONResponse:
    return JSONResponse({"detail": e.message, "code": e.code}, status_code=e.status)


def _safe_next(nxt: str | None) -> str:
    # Only same-site relative paths (no //host, no scheme): never an open redirect.
    return nxt if nxt and re.fullmatch(r"/[A-Za-z0-9_\-/?=&.]*", nxt) and \
        not nxt.startswith("//") else "/scan"


# --- sign-in -------------------------------------------------------------------------------

DEMO_PARTIES = ("exporter", "importer", "forwarder", "admin")


@router.post("/demo/as")
def demo_as(request: Request, party: str = Form(..., max_length=20), next: str = Form("/"),
            conn=Depends(get_conn)):
    """DEMO_MODE only: switch between the four demo accounts without a password."""
    if not settings.demo_mode or party not in DEMO_PARTIES:
        raise HTTPException(404)
    u = conn.execute("SELECT * FROM users WHERE party = %s ORDER BY id LIMIT 1",
                     (party,)).fetchone()
    if u is None:
        raise HTTPException(404)
    nxt = _safe_next(next or "/")
    if nxt.startswith("/login"):
        nxt = "/"
    r = RedirectResponse(nxt, status_code=303)
    r.set_cookie(auth.COOKIE, auth.make_session(u["id"]), **auth.cookie_kwargs(request))
    return r


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str | None = None):
    return render(request, "login.html", active="login", next=_safe_next(next), error=None)


@router.post("/login")
def login(request: Request, email: str = Form(..., max_length=200),
          password: str = Form(..., max_length=200), next: str = Form("/scan"),
          conn=Depends(get_conn)):
    u = auth.authenticate(conn, email, password)
    if u is None:
        return render(request, "login.html", active="login", next=_safe_next(next),
                      error="Email or password is wrong.")
    r = RedirectResponse(_safe_next(next), status_code=303)
    r.set_cookie(auth.COOKIE, auth.make_session(u["id"]), **auth.cookie_kwargs(request))
    return r


@router.post("/logout")
def logout():
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(auth.COOKIE, path="/")
    return r


# --- scan pages ----------------------------------------------------------------------------

@router.get("/scan", response_class=HTMLResponse)
def scan_home(request: Request, conn=Depends(get_conn)):
    me = auth.current_user(request)
    if me is None:
        return RedirectResponse("/login?next=/scan", status_code=303)
    rows = conn.execute("SELECT s.*, l.origin_iata AS o, l.dest_iata AS d FROM shipments s"
                        " LEFT JOIN lanes l ON l.id = s.lane_id ORDER BY s.created_at").fetchall()
    due = [(s, service.allowed_kinds(me, s)) for s in rows]
    return render(request, "scan_home.html", active="scan", me=me,
                  due=[(s, k) for s, k in due if k])


@router.get("/scan/{sid}", response_class=HTMLResponse)
def scan_page(request: Request, sid: str, conn=Depends(get_conn)):
    me = auth.current_user(request)
    if me is None:
        return RedirectResponse(f"/login?next=/scan/{sid}", status_code=303)
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None:
        raise HTTPException(404)
    kinds = service.allowed_kinds(me, s)
    if not kinds and me["party"] != "admin":
        raise HTTPException(404)           # never show other organisations' shipments
    grant = {k: service.open_grant(conn, sid, k) for k in kinds}
    # Demo shipments carry a built-in, valid air waybill (the same one a replay would use), so
    # nobody has to type one on stage. Real shipments still take the AWB from the paperwork.
    from app.demo.replay import demo_awb
    awb_default = s["awb_number"] or (demo_awb(sid) if settings.demo_mode and s["is_demo"] else "")
    return render(request, "scan.html", active="scan", me=me, s=s, kinds=kinds, grant=grant,
                  awb_default=awb_default,
                  ttl=service.CHALLENGE_TTL_S, demo=settings.demo_mode)


# --- scan API ------------------------------------------------------------------------------

class JwkIn(BaseModel):
    public_key_jwk: dict[str, Any]


class ChallengeIn(BaseModel):
    shipment_id: str = Field(max_length=64)
    kind: str = Field(max_length=20)


class SignIn(BaseModel):
    shipment_id: str = Field(max_length=64)
    code: str = Field(min_length=6, max_length=6)


@router.post("/scanner-devices")
def register_scanner(body: JwkIn, user=Depends(auth.require_user), conn=Depends(get_conn)):
    try:
        row = service.register_scanner(conn, user, body.public_key_jwk)
    except service.ScanRejected as e:
        return _err(e)
    conn.commit()
    return {"scanner_device_id": row["id"], "status": row["status"]}


@router.post("/scans/challenge")
def challenge(body: ChallengeIn, user=Depends(auth.require_user), conn=Depends(get_conn)):
    try:
        r = service.issue_challenge(conn, user, body.shipment_id, body.kind)
    except service.ScanRejected as e:
        return _err(e)
    conn.commit()
    return r


@router.post("/logger-sim/sign-challenge")
def logger_sign(body: SignIn, user=Depends(auth.require_user), conn=Depends(get_conn)):
    try:
        return service.logger_sim_sign(conn, user, body.shipment_id, body.code)
    except service.ScanRejected as e:
        return _err(e)


@router.post("/scans")
async def submit(request: Request, bundle: str = Form(..., max_length=64_000),
                 bundle_sig: str = Form(..., max_length=200), photo: UploadFile = File(...),
                 user=Depends(auth.require_user)):
    data = await photo.read(service.MAX_PHOTO_BYTES + 1)
    from starlette.concurrency import run_in_threadpool
    # Cloudflare adds the visitor's network country (S6); absent locally.
    country = request.headers.get("cf-ipcountry")
    country = country if country and re.fullmatch(r"[A-Z]{2}", country) else None
    return await run_in_threadpool(_submit_sync, user, bundle, bundle_sig, data, country)


def _submit_sync(user, bundle, sig, data, country):
    from app import db
    with db.connect() as conn:
        try:
            r = service.submit_scan(conn, user, bundle, sig, data, country)
        except service.ScanRejected as e:
            return _err(e)
        conn.commit()
        return r


@router.post("/admin/simulation")
def arm_simulation(shipment_id: str = Form(..., max_length=64), kind: str = Form(...),
                   user=Depends(auth.require_party("admin")), conn=Depends(get_conn)):
    from urllib.parse import quote
    try:
        service.arm_simulation(conn, user, shipment_id, kind)
    except service.ScanRejected as e:
        from app.web.routes import _back
        return _back(shipment_id, e.message, ok=False)
    conn.commit()
    return RedirectResponse(f"/shipments/{quote(shipment_id)}#scans", status_code=303)


# --- G11 mailbox + photos ------------------------------------------------------------------

@router.get("/outbox", response_class=HTMLResponse)
def outbox(request: Request, conn=Depends(get_conn)):
    me = auth.current_user(request)
    if me is None:
        return RedirectResponse("/login?next=/outbox", status_code=303)
    if me["party"] == "admin":
        msgs = conn.execute("SELECT * FROM outbox ORDER BY at DESC LIMIT 100").fetchall()
    else:                                   # your own organisation's mail only
        msgs = conn.execute(
            "SELECT o.* FROM outbox o JOIN shipments s ON s.id = o.shipment_id"
            " WHERE o.to_party = %s AND %s IN (s.exporter_id, s.importer_id)"
            " ORDER BY o.at DESC LIMIT 100", (me["party"], me["org_id"])).fetchall()
    return render(request, "outbox.html", active="outbox", msgs=msgs)


@router.get("/photos/{sha}")
def photo(sha: str, user=Depends(auth.require_user), conn=Depends(get_conn)):
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise HTTPException(404)
    rows = conn.execute("SELECT p.*, s.exporter_id, s.importer_id, s.forwarder_id FROM photos p"
                        " JOIN checkpoints c ON c.id = p.checkpoint_id JOIN shipments s"
                        " ON s.id = c.shipment_id WHERE p.sha256 = %s", (sha,)).fetchall()
    if not rows:
        raise HTTPException(404)
    mine = [r for r in rows if user["party"] == "admin" or user["org_id"] in
            (r["exporter_id"], r["importer_id"], r["forwarder_id"])]
    if not mine:
        raise HTTPException(403)
    row = mine[0]
    path = service.photo_dir() / row["storage_path"]
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type=row["content_type"])
