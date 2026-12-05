"""Server-rendered portal pages (Jinja2 + HTMX) and the small JSON APIs they call.

Read-only views over real data. Every query is parameterised; filter values are validated
against known codes before use.
"""

import os
from datetime import UTC, datetime
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
from fastapi import File, UploadFile, APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import audit, db, geo, reference
from app.config import settings
from app.state_machine import SHIPMENT_STATES
from app.rules import service as rules_service
from app.verifier import service as verifier
from app.verifier.core import CHECKS

# Key for signing one-shot status messages: SECRET_KEY, or a per-process random key.
_FLASH_KEY = (os.environ.get("SECRET_KEY", "") if len(os.environ.get("SECRET_KEY", "")) >= 32
              and os.environ.get("SECRET_KEY") != "change-me"
              else __import__("secrets").token_hex(32)).encode()
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()

COUNTRY_NAMES = {"IN": "India", "AE": "United Arab Emirates", "NL": "Netherlands",
                 "GB": "United Kingdom", "US": "United States", "KE": "Kenya"}
PRODUCT_NAMES = {"chilled_seafood": "Chilled seafood", "cut_flowers": "Cut flowers",
                 "fresh_produce": "Fresh produce"}
MAIN_PATH = ["DRAFT", "TERMS_PROPOSED", "TERMS_APPROVED", "QUOTED", "ACCEPTED", "DEPOSIT_PAID",
             "IN_EXPORTER_LEG", "IN_CARRIER_LEG", "IN_IMPORTER_LEG", "DELIVERED", "VERIFIED",
             "IN_REVIEW_WINDOW", "FINALISED", "SETTLED"]
IN_TRANSIT = {"IN_EXPORTER_LEG", "IN_CARRIER_LEG", "IN_IMPORTER_LEG"}


def get_conn() -> Iterator[psycopg.Connection]:
    with db.connect() as conn:
        yield conn


def money(minor: int | None, currency: str | None) -> str:
    if minor is None:
        return "—"
    sym = {"usd": "$", "eur": "€", "gbp": "£", "aed": "AED "}.get((currency or "").lower(),
                                                                  (currency or "").upper() + " ")
    return f"{sym}{minor // 100:,}.{minor % 100:02d}"


def duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    h, m = divmod(seconds // 60, 60)
    return f"{h}h {m:02d}m"


TEMPLATES.env.filters["money"] = money
TEMPLATES.env.filters["duration"] = duration
TEMPLATES.env.filters["pct"] = lambda bp: f"{bp // 100}%" if bp % 100 == 0 else \
    f"{bp // 100}.{bp % 100:02d}".rstrip("0") + "%"
TEMPLATES.env.filters["degmin"] = lambda mdm: f"{(mdm or 0) // 1000:,}.{(mdm or 0) % 1000 // 100}"
TEMPLATES.env.filters["celsius"] = lambda mc: "—" if mc is None else \
    f"{'-' if mc < 0 else ''}{abs(mc) // 1000}.{abs(mc) % 1000 // 100} °C"
TEMPLATES.env.filters["timestamp_date"] = lambda ts: datetime.fromtimestamp(ts, UTC).strftime(
    "%d %b %Y")
TEMPLATES.env.filters["short"] = lambda h, n=10: (h or "")[:n]
from app.rules import terms as _terms_mod  # noqa: E402
TEMPLATES.env.globals["terms_summary"] = _terms_mod.summary
TEMPLATES.env.globals["deposit_of"] = _terms_mod.deposit_minor
TEMPLATES.env.globals.update(country_names=COUNTRY_NAMES, product_names=PRODUCT_NAMES,
                             demo_mode=lambda: settings.demo_mode)


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    from app import auth
    ctx.setdefault("me", auth.current_user(request))
    return TEMPLATES.TemplateResponse(request, name, ctx)


# --- queries ----------------------------------------------------------------------------------

def _lanes(conn) -> list[dict]:
    return conn.execute(
        "SELECT l.*, o.city AS origin_city, d.city AS dest_city, r.min_block_s, r.typical_block_s,"
        " r.max_block_s, r.verified AS route_verified, r.source AS route_source,"
        " r.operators_json, (SELECT count(*) FROM shipments s WHERE s.lane_id = l.id"
        "  AND s.archived_at IS NULL) AS shipments"
        " FROM lanes l JOIN airports o ON o.iata = l.origin_iata"
        " JOIN airports d ON d.iata = l.dest_iata"
        " LEFT JOIN routes r ON r.origin_iata = l.origin_iata AND r.dest_iata = l.dest_iata"
        " ORDER BY l.payments_enabled DESC, l.origin_country, l.id").fetchall()


def _shipments(conn, origin: str | None, dest: str | None, lane: str | None,
               state: str | None) -> list[dict]:
    where, args = ["s.archived_at IS NULL"], []
    if origin:
        where.append("l.origin_country = %s"); args.append(origin)
    if dest:
        where.append("l.dest_country = %s"); args.append(dest)
    if lane:
        where.append("s.lane_id = %s"); args.append(lane)
    if state:
        where.append("s.state = %s"); args.append(state)
    sql = ("SELECT s.*, e.name AS exporter_name, i.name AS importer_name, l.origin_country,"
           " l.dest_country, l.product, l.payments_enabled,"
           " (SELECT verdict FROM verifications v WHERE v.shipment_id = s.id"
           "  ORDER BY v.at DESC, v.id DESC LIMIT 1) AS verdict,"
           " (SELECT discount_minor FROM adjustments a WHERE a.shipment_id = s.id) AS discount_minor,"
           " (SELECT count(*) FROM claims c WHERE c.shipment_id = s.id"
           "  AND c.status IN ('OPEN', 'DRAFTED')) AS claims_open,"
           " (SELECT count(*) FROM claims c WHERE c.shipment_id = s.id"
           "  AND c.status = 'SENT') AS claims_sent"
           " FROM shipments s JOIN exporters e ON e.id = s.exporter_id"
           " JOIN importers i ON i.id = s.importer_id LEFT JOIN lanes l ON l.id = s.lane_id")
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql + " ORDER BY s.created_at DESC LIMIT 200", args).fetchall()


def outcomes(rows: list[dict]) -> dict[str, Any]:
    """Summary line for the (filtered) shipments table: what the evidence decided."""
    cur = {r["currency"] for r in rows if r["discount_minor"]}
    return {"total": len(rows), "capped": len(rows) >= 200,
            "verified": sum(r["verdict"] == "pass" for r in rows),
            "review": sum(r["state"] == "MANUAL_REVIEW" for r in rows),
            "adjusted": sum(1 for r in rows if r["discount_minor"]),
            "discount_minor": sum(r["discount_minor"] or 0 for r in rows),
            "currency": cur.pop() if len(cur) == 1 else None,
            "claims_open": sum(r["claims_open"] for r in rows),
            "claims_sent": sum(r["claims_sent"] for r in rows)}


TEMPLATES.env.globals["outcomes"] = outcomes


def _filters(conn) -> dict[str, list]:
    lanes = conn.execute("SELECT id, origin_iata, dest_iata, origin_country, dest_country"
                         " FROM lanes ORDER BY id").fetchall()
    return {"origins": sorted({l["origin_country"] for l in lanes}),
            "dests": sorted({l["dest_country"] for l in lanes}),
            "lanes": lanes, "states": SHIPMENT_STATES}


def _check_filter(value: str | None, allowed: list[str]) -> str | None:
    if value in (None, ""):
        return None
    if value not in allowed:
        raise HTTPException(400, "unknown filter value")
    return value


# --- pages ------------------------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, conn=Depends(get_conn)):
    rows = _shipments(conn, None, None, None, None)
    states = Counter(r["state"] for r in rows)
    chain = audit.verify_chain(conn)
    places = conn.execute("SELECT count(*) FILTER (WHERE verified_at IS NOT NULL) AS verified,"
                          " count(*) AS total FROM places").fetchone()
    return render(request, "dashboard.html", active="dashboard", shipments=rows,
                  filters=_filters(conn), lanes=_lanes(conn), chain=chain, places=places,
                  kpi={"total": len(rows),
                       "in_transit": sum(states[s] for s in IN_TRANSIT),
                       "review": states["MANUAL_REVIEW"], "settled": states["SETTLED"]},
                  sel={})


@router.get("/ui/shipments", response_class=HTMLResponse)
def shipments_partial(request: Request, origin: str | None = None, dest: str | None = None,
                      lane: str | None = None, state: str | None = None, conn=Depends(get_conn)):
    f = _filters(conn)
    origin = _check_filter(origin, f["origins"])
    dest = _check_filter(dest, f["dests"])
    lane = _check_filter(lane, [l["id"] for l in f["lanes"]])
    state = _check_filter(state, f["states"])
    return render(request, "partials/shipments_table.html",
                  shipments=_shipments(conn, origin, dest, lane, state))


@router.get("/shipments", response_class=HTMLResponse)
def shipments_page(request: Request, origin: str | None = None, dest: str | None = None,
                   lane: str | None = None, state: str | None = None, conn=Depends(get_conn)):
    f = _filters(conn)
    sel = {"origin": _check_filter(origin, f["origins"]), "dest": _check_filter(dest, f["dests"]),
           "lane": _check_filter(lane, [l["id"] for l in f["lanes"]]),
           "state": _check_filter(state, f["states"])}
    return render(request, "shipments.html", active="shipments", filters=f, sel=sel,
                  shipments=_shipments(conn, sel["origin"], sel["dest"], sel["lane"],
                                       sel["state"]))


@router.get("/shipments/new", response_class=HTMLResponse)
def new_shipment_page(request: Request, conn=Depends(get_conn)):
    """Exporter (own company) or admin: start a shipment on a fully registered lane."""
    from app import auth
    from app.models import new_shipment as ns
    me = auth.current_user(request)
    if me is None or me["party"] not in ("exporter", "admin"):
        return RedirectResponse("/login?next=/shipments/new", status_code=303)
    opts = ns.options(conn, me)
    return render(request, "new_shipment.html", active="shipments",
                  ready=[o for o in opts if o["ready"]],
                  blocked=[o for o in opts if not o["ready"]],
                  error=flash(request, "err"), max_usd=ns.MAX_GOODS_MINOR // 100)


@router.get("/shipments/{sid}", response_class=HTMLResponse)
def shipment_detail(request: Request, sid: str, conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT s.*, e.name AS exporter_name, i.name AS importer_name, l.origin_country,"
        " l.dest_country, l.product, l.payments_enabled, t.canonical_hash AS terms_hash"
        " FROM shipments s JOIN exporters e ON e.id = s.exporter_id"
        " JOIN importers i ON i.id = s.importer_id LEFT JOIN lanes l ON l.id = s.lane_id"
        " LEFT JOIN terms t ON t.id = s.terms_id WHERE s.id = %s", (sid,)).fetchall()
    if not rows:
        raise HTTPException(404, "shipment not found")
    s = rows[0]
    checkpoints = conn.execute("SELECT c.*, u.party FROM checkpoints c JOIN users u"
                               " ON u.id = c.user_id WHERE c.shipment_id = %s"
                               " ORDER BY c.chain_seq", (sid,)).fetchall()
    entries = conn.execute("SELECT * FROM audit_log WHERE shipment_id = %s ORDER BY seq DESC"
                           " LIMIT 100", (sid,)).fetchall()
    expected = {k: reference.expected_places(conn, s, k) for k in
                ("dispatch", "handover", "collection", "delivery")}
    inp, srow = verifier.load_inputs(conn, sid)
    report = verifier.verify(inp)          # preview: always recomputed from the signed bytes
    devices = [{"device_id": d.device_id, "position": d.position, "status": d.status,
                "records": len(d.rows),
                "readings": sum(r.type == "reading" for r in d.rows)} for d in inp.devices]
    latest = verifier.latest(conn, sid)
    pricing = rules_service.summary(conn, sid)
    stripe_refs = conn.execute("SELECT * FROM stripe_refs WHERE shipment_id = %s",
                               (sid,)).fetchone()
    terms_row = conn.execute("SELECT * FROM terms WHERE id = %s", (s["terms_id"],)).fetchone() \
        if s["terms_id"] else None
    terms = srow["terms_body"] or {}
    inv = _invoice_view(conn, s, stripe_refs)
    drafting = None
    from app import auth as _auth
    viewer = _auth.current_user(request)
    if s["state"] == "DRAFT" and viewer and viewer["party"] == "exporter" and \
            viewer["org_id"] == s["exporter_id"]:                  # the exporter's documents only
        from app.ai import drafter
        prop = drafter.latest(conn, sid)
        drafting = {"docs": drafter.documents(conn, sid), "proposal": prop,
                    "prefill": drafter.form_values(prop), "schedule": drafter.schedule(prop),
                    "max_docs": drafter.MAX_DOCS}
    from app.ai import explainer
    from app.claims import agent as claims_agent
    explanation = explainer.latest(conn, sid) if pricing else None
    claims = claims_agent.for_shipment(conn, sid)
    airline: dict[str, list] = {}
    for g in inp.guardrails:
        if g["guardrail"] in ("G7", "G8") and g.get("kind"):
            airline.setdefault(g["kind"], []).append(g)
    return render(request, "shipment.html", active="shipments", s=s, checkpoints=checkpoints,
                  entries=entries, expected=expected, main_path=MAIN_PATH, report=report,
                  devices=devices, readings_total=sum(d["readings"] for d in devices),
                  staged_replay=__import__("app.demo.stage", fromlist=["x"]).is_staged_replay(sid),
                  live_twin=__import__("app.demo.stage", fromlist=["x"]).live_twin(sid),
                  logger_paired=conn.execute("SELECT 1 FROM shipment_devices WHERE shipment_id"
                                             " = %s LIMIT 1", (sid,)).fetchone() is not None,
                  range_mC=terms.get("range_mC"), checks=CHECKS, latest_verification=latest,
                  matches_stored=bool(latest and latest["input_hash"] == report.input_hash),
                  pricing=pricing, stripe_refs=stripe_refs, terms_row=terms_row, inv=inv,
                  airline=airline, drafting=drafting, explanation=explanation,
                  claims=claims, now_utc=datetime.now(UTC),
                  flash_ok=flash(request, "ok"), flash_err=flash(request, "err"),
                  deposit_flag=request.query_params.get("deposit"))


@router.get("/loggers", response_class=HTMLResponse)
def loggers_page(request: Request):
    """Why a temperature logger: what rules, claims law and insurers ask for (sourced)."""
    from app.web import compliance
    return render(request, "loggers.html", active="loggers", rules=compliance.RULES,
                  gap_note=compliance.GAP_NOTE)


@router.get("/loggers/cases", response_class=HTMLResponse)
def loggers_cases_page(request: Request):
    """Whether a logger or recorder was part of the evidence in each Real cases entry."""
    from app.web import cases, compliance
    rows = [(c, *compliance.LOGGER_IN_CASES[c["id"]]) for c in cases.CASES
            if c["id"] in compliance.LOGGER_IN_CASES]
    return render(request, "loggers_cases.html", active="loggers-cases", rows=rows,
                  present=sum(r[1] == "yes" for r in rows))


@router.get("/discount", response_class=HTMLResponse)
def discount_page(request: Request):
    """How the price reduction is worked out, from the same terms the rules engine reads."""
    import json as _json
    from app.rules import terms as T
    body = T.worked_example()
    tiers = [{"from_dm": t["from_mdm"] / 1000, "pct": t["pct_bp"] / 100} for t in body["tiers"]]
    tol_min = body["tolerance_s"] // 60
    over = [1, 2, 3, 4]
    table = [{"pct": t["pct"], "from_dm": t["from_dm"],
              "minutes": [max(tol_min, -(-int(t["from_dm"]) // o)) for o in over]}
             for t in tiers if t["from_dm"] > 0]
    goods = body["goods_value_minor"] / 100
    return render(request, "discount.html", active="discount", tiers=tiers, table=table,
                  over=over, tol_min=tol_min, cap=body["cap_bp"] / 100, goods=goods,
                  range_c=(body["range_mC"]["min"] / 1000, body["range_mC"]["max"] / 1000),
                  gap_min=body["gap_rule"]["max_gap_s"] // 60,
                  config=_json.dumps({"tiers": tiers, "tol_min": tol_min,
                                      "cap": body["cap_bp"] / 100, "goods": goods}))


@router.get("/cases", response_class=HTMLResponse)
def cases_page(request: Request):
    """Real court cases about temperature-damaged cargo (static, sourced content)."""
    from app.web import cases
    return render(request, "cases.html", active="cases", cases=cases.CASES,
                  precedents=cases.PRECEDENTS, patterns=cases.PATTERNS, fraud=cases.FRAUD,
                  tradelens=cases.TRADELENS)


@router.get("/lanes", response_class=HTMLResponse)
def lanes_page(request: Request, conn=Depends(get_conn)):
    airports = conn.execute("SELECT * FROM airports ORDER BY iata").fetchall()
    return render(request, "lanes.html", active="lanes", lanes=_lanes(conn), airports=airports)


@router.get("/places", response_class=HTMLResponse)
def places_page(request: Request, conn=Depends(get_conn)):
    places = conn.execute("SELECT p.*, a.country AS airport_country FROM places p"
                          " LEFT JOIN airports a ON a.iata = p.airport_iata"
                          " ORDER BY p.verified_at IS NULL, p.kind, p.id").fetchall()
    shipments = conn.execute("SELECT id, origin_iata, dest_iata, awb_number FROM shipments"
                             " WHERE lane_id IS NOT NULL AND archived_at IS NULL"
                             " ORDER BY created_at").fetchall()
    return render(request, "places.html", active="places", places=places, shipments=shipments)


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, before: int | None = Query(None, ge=1), conn=Depends(get_conn)):
    chain = audit.verify_chain(conn)
    return render(request, "audit.html", active="audit", chain=chain,
                  entries=_audit_rows(conn, before), paginate=True)


@router.get("/ui/audit", response_class=HTMLResponse)
def audit_partial(request: Request, before: int = Query(..., ge=1), conn=Depends(get_conn)):
    return render(request, "partials/audit_rows.html", entries=_audit_rows(conn, before),
                  paginate=True)


def _audit_rows(conn, before: int | None) -> list[dict]:
    if before:
        return conn.execute("SELECT * FROM audit_log WHERE seq < %s ORDER BY seq DESC LIMIT 50",
                            (before,)).fetchall()
    return conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT 50").fetchall()


# --- JSON for the maps / charts ------------------------------------------------------------

@router.get("/api/network")
def network(conn=Depends(get_conn)) -> dict:
    airports = conn.execute("SELECT iata, name, city, country, lat_e7, lng_e7 FROM airports"
                            " ORDER BY iata").fetchall()
    return {"airports": airports,
            "lanes": [{k: l[k] for k in ("id", "origin_iata", "dest_iata", "origin_country",
                                         "dest_country", "product", "payments_enabled",
                                         "min_block_s", "typical_block_s", "max_block_s",
                                         "route_verified")} for l in _lanes(conn)]}


@router.get("/api/places")
def places_geojson(conn=Depends(get_conn)) -> dict:
    rows = conn.execute("SELECT * FROM places ORDER BY id").fetchall()
    return {"type": "FeatureCollection", "features": [{
        "type": "Feature", "geometry": p["polygon_geojson"],
        "properties": {"id": p["id"], "name": p["name"], "kind": p["kind"],
                       "airport": p["airport_iata"], "buffer_m": p["buffer_m"],
                       "verified": p["verified_at"] is not None,
                       "source_ref": p["source_ref"], "airlines": p["airline_prefixes"]},
    } for p in rows]}


class GeofenceProbe(BaseModel):
    # Exactly one of: a shipment's scan plan (shipment_id + kind [+ awb]) or one place (place_id).
    shipment_id: str | None = None
    place_id: str | None = Field(None, max_length=64)
    kind: str = Field("handover", pattern="^(dispatch|handover|collection|delivery)$")
    lat_e7: int = Field(ge=-900_000_000, le=900_000_000)
    lng_e7: int = Field(ge=-1_800_000_000, le=1_800_000_000)
    accuracy_m: int = Field(ge=0, le=5000)
    awb: str | None = Field(None, max_length=20)


@router.post("/api/geofence/check")
def geofence_check(probe: GeofenceProbe, conn=Depends(get_conn)) -> dict:
    """Read-only probe for the Places page: what would the geofence decide for this fix?"""
    if (probe.shipment_id is None) == (probe.place_id is None):
        raise HTTPException(422, "give exactly one of shipment_id or place_id")
    if probe.place_id is not None:
        place = conn.execute("SELECT * FROM places WHERE id = %s", (probe.place_id,)).fetchone()
        if place is None:
            raise HTTPException(404, "place not found")
        # Same rule as live scans: an unverified place is never used, so the result is a flag.
        places = [place] if place["verified_at"] is not None else []
    else:
        s = conn.execute("SELECT * FROM shipments WHERE id = %s", (probe.shipment_id,)).fetchone()
        if s is None:
            raise HTTPException(404, "shipment not found")
        places = reference.expected_places(conn, s, probe.kind, probe.awb)
    r = geo.check(probe.lat_e7, probe.lng_e7, probe.accuracy_m, places)
    return {**r.as_dict(), "expected_places": [p["id"] for p in places]}


# --- money path actions: the signed-in user acts (money_path checks the organisation) --------

def _invoice_view(conn, s, refs) -> dict | None:
    """Invoice card: expected lines from stored rows + Stripe's own read-back state."""
    if not refs or not refs["invoice_id"] or s["state"] not in (
            "IN_REVIEW_WINDOW", "MANUAL_REVIEW", "FINALISED", "SETTLED"):
        return None
    from app.billing import finalise, money_path
    try:
        b = finalise.basis(conn, s["id"])
    except money_path.MoneyPathError:
        return None
    from app.billing import negotiation
    from app.verifier import service as verifier
    ver = verifier.latest(conn, s["id"])
    flags = [f for f in (ver["failures_json"] or []) if f.get("severity") != "pass"] \
        if ver and ver["verdict"] != "pass" else []
    return {"b": b, "signed": finalise.signoffs(conn, s["id"], b["hash"]),
            "neg": negotiation.view(conn, s["id"]), "flags": flags,
            "computed_minor": b["total_minor"] + b["seller_minor"],
            "hours_left": finalise.review_hours_left(refs),
            "window_open": not finalise.window_ended(refs),
            "queries": conn.execute("SELECT * FROM review_queries WHERE shipment_id = %s"
                                    " ORDER BY created_at", (s["id"],)).fetchall(),
            "sellers": conn.execute("SELECT * FROM seller_adjustments WHERE shipment_id = %s"
                                    " ORDER BY created_at", (s["id"],)).fetchall(),
            "meters": conn.execute("SELECT * FROM meter_events WHERE shipment_id = %s",
                                   (s["id"],)).fetchall()}


@router.get("/billing", response_class=HTMLResponse)
def billing(request: Request, conn=Depends(get_conn)):
    """The exporter's ColdProof bill (our usage billing, sandbox B). Exporter: their own;
    admin: the demo exporter's. Everyone else is sent to sign in."""
    from app import auth
    from app.billing import platform
    from app.billing.stripe_client import platform_client
    me = auth.current_user(request)
    if me is None or me["party"] not in ("exporter", "admin"):
        return RedirectResponse("/login?next=/billing", status_code=303)
    exp = conn.execute("SELECT * FROM exporters WHERE id = %s", (me["org_id"],)).fetchone() \
        if me["party"] == "exporter" else \
        conn.execute("SELECT * FROM exporters ORDER BY id LIMIT 1").fetchone()
    if exp is None:
        raise HTTPException(404, "no exporter account")
    exp_id = exp["id"]
    try:
        client = platform_client()
    except Exception:
        client = None
    return render(request, "billing.html", active="billing", exp=exp,
                  b=platform.bill(conn, client, exp_id))


def _ui_user(request: Request) -> dict:
    from app import auth
    u = auth.current_user(request)
    if u is None:
        raise HTTPException(401, "sign in first")
    return u

def _flash_sig(kind: str, msg: str) -> str:
    import hashlib
    import hmac
    return hmac.new(_FLASH_KEY, f"{kind}|{msg}".encode(), hashlib.sha256).hexdigest()[:32]


def _back(sid: str, msg: str, ok: bool = True) -> RedirectResponse:
    """Status message for the next page, signed so a crafted link cannot show fake notices."""
    from urllib.parse import quote
    kind, msg = ("ok" if ok else "err"), msg[:300]
    return RedirectResponse(f"/shipments/{quote(sid)}?{kind}={quote(msg)}"
                            f"&sig={_flash_sig(kind, msg)}", status_code=303)


@router.post("/ui/shipments/{sid}/demo-logger")
def ui_demo_logger(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    """Demo: start the script logger for live phone scans (exporter of the shipment or admin)."""
    from app.scans import service
    try:
        r = service.start_demo_logger(conn, user, sid)
    except service.ScanRejected as e:
        conn.rollback()
        return _back(sid, f"Logger not started: {e.message}", ok=False)
    return _back(sid, f"Demo logger {r['device_id']} is recording and paired to this shipment. "
                 "Open the scanner to make the dispatch scan.")


@router.post("/ui/shipments/new")
def ui_new_shipment(choice: str = Form(..., max_length=300),
                    goods_value: str = Form(..., max_length=20),
                    user=Depends(_ui_user), conn=Depends(get_conn)):
    from urllib.parse import quote
    from app.models import new_shipment as ns

    def again(msg: str) -> RedirectResponse:
        msg = msg[:300]
        return RedirectResponse(f"/shipments/new?err={quote(msg)}&sig={_flash_sig('err', msg)}",
                                status_code=303)
    if user["party"] not in ("exporter", "admin"):
        return again("only an exporter or an admin can start a shipment")
    try:
        minor = _usd_minor(goods_value)
        row = ns.start(conn, user, choice, minor)
    except (ValueError, ns.NewShipmentError) as e:
        conn.rollback()
        return again(str(e))
    return _back(row["id"], "Shipment started. Next: upload the purchase order (or set the "
                 "terms by hand), then create the quote for the importer.")


def flash(request: Request, kind: str) -> str | None:
    import hmac
    msg = request.query_params.get(kind)
    sig = request.query_params.get("sig", "")
    if msg and hmac.compare_digest(sig, _flash_sig(kind, msg)):
        return msg
    return None


def _c_to_mc(value: str) -> int:
    from decimal import Decimal, DecimalException, InvalidOperation
    try:
        d = Decimal(value.strip())
        if not d.is_finite():
            raise InvalidOperation
        mc = d * 1000
    except (DecimalException, AttributeError):
        raise ValueError(f"not a number: {value!r}") from None
    if mc != mc.to_integral_value():
        raise ValueError("temperatures to at most 3 decimals")
    return int(mc)


def _money_action(sid: str, fn, ok_msg: str):
    from app.billing import money_path, stripe_client
    try:
        result = fn()
    except money_path.MoneyPathError as e:
        return _back(sid, e.message, ok=False)
    except stripe_client.StripeConfigError as e:
        return _back(sid, f"Stripe not configured: {e}", ok=False)
    except Exception as e:                                   # Stripe API errors
        import stripe
        if isinstance(e, stripe.StripeError):
            return _back(sid, f"Stripe: {e.user_message or type(e).__name__}", ok=False)
        raise
    return result if isinstance(result, RedirectResponse) else _back(sid, ok_msg)


@router.post("/ui/shipments/{sid}/terms")
def ui_terms(sid: str, incoterm: str = Form(...), place: str = Form(...),
             range_min: str = Form(...), range_max: str = Form(...),
             tolerance_min: int = Form(...), deposit_pct: int = Form(...),
             guarantee: bool = Form(False), proposal_id: str = Form("", max_length=40),
             schedule: str = Form("default", max_length=10),
             user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.ai import drafter
    from app.billing import money_path
    from app.rules import terms as T
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None:
        raise HTTPException(404)
    prop = conn.execute("SELECT * FROM term_proposals WHERE id = %s AND shipment_id = %s",
                        (proposal_id, sid)).fetchone() if proposal_id else None
    if proposal_id and prop is None:
        return _back(sid, "that proposal does not belong to this shipment", ok=False)
    sched = (drafter.schedule(prop) or {}) if schedule == "draft" else {}
    lane = conn.execute("SELECT product FROM lanes WHERE id = %s", (s["lane_id"],)).fetchone()
    try:
        body = T.worked_example(**sched, product=lane["product"] if lane else "chilled_seafood",
            incoterm={"code": incoterm, "place": place.strip()},
            leg_bearer=T.default_leg_bearer(incoterm, guarantee) if incoterm in
            T.CARRIER_LEG_BEARER else {},
            guarantee_whole_trip=guarantee,
            range_mC={"min": _c_to_mc(range_min), "max": _c_to_mc(range_max)},
            tolerance_s=tolerance_min * 60, deposit_pct_bp=deposit_pct * 100,
            goods_value_minor=s["goods_value_minor"], currency=s["currency"])
    except ValueError as e:
        return _back(sid, str(e), ok=False)

    provenance = None
    if prop is not None:
        given = {"incoterm": incoterm, "place": place.strip(), "range_min": range_min.strip(),
                 "range_max": range_max.strip(), "tolerance_min": tolerance_min,
                 "deposit_pct": deposit_pct}
        ai = drafter.form_values(prop)
        st = drafter.form_status(prop)

        def same(k):
            if k not in ai:
                return False
            try:
                return float(ai[k]) == float(given[k])
            except (TypeError, ValueError):
                return str(ai[k]) == str(given[k])
        provenance = {"cited_kept": sorted(k for k in given if same(k) and st.get(k) == "cited"),
                      "default_kept": sorted(k for k in given if same(k)
                                             and st.get(k) == "default"),
                      "entered_or_edited": sorted(k for k in given if not same(k)),
                      "schedule": "documents" if sched else "default"}

    def go():
        money_path.freeze_terms(conn, sid, body, user["id"], proposal_id=prop and prop["id"],
                                provenance=provenance)
        conn.commit()
    return _money_action(sid, go, "Terms frozen and hashed")


def _draft_action(sid: str, fn, ok_msg: str):
    from app.ai import drafter
    try:
        r = fn()
    except drafter.DraftError as e:
        return _back(sid, e.message, ok=False)
    return r if isinstance(r, RedirectResponse) else _back(sid, ok_msg)


@router.post("/ui/shipments/{sid}/documents")
async def ui_documents(sid: str, files: list[UploadFile] = File(...), user=Depends(_ui_user),
                       conn=Depends(get_conn)):
    from app.ai import drafter
    if len(files) > drafter.MAX_DOCS:
        return _back(sid, f"at most {drafter.MAX_DOCS} documents", ok=False)
    blobs = [(f.filename or "document.txt", await f.read(drafter.MAX_BYTES + 1)) for f in files]

    def go():
        names = []
        for name, data in blobs:
            names.append(drafter.upload(conn, sid, user["id"], name, data)["filename"])
            conn.commit()
        return _back(sid, f"Uploaded {', '.join(names)}")
    try:
        return _draft_action(sid, go, "")
    finally:
        conn.rollback()


@router.post("/ui/shipments/{sid}/draft")
def ui_draft(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.ai import drafter

    def go():
        r = drafter.draft(conn, sid, user["id"])
        conn.commit()
        if r["status"] != "proposed":
            return _back(sid, f"The AI draft is unavailable ({r['reason']}). Fill the form "
                         "by hand; nothing else changes.", ok=False)
        f = r["result"]["fields"]
        n = sum(x["status"] == "cited" for x in f.values())
        return _back(sid, f"Draft ready: {n} values backed by your documents. Check each one "
                     "below, then freeze the terms.")
    return _draft_action(sid, go, "")


@router.post("/ui/shipments/{sid}/quote")
def ui_quote(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    from app import api
    from app.billing import money_path

    def go():
        money_path.create_quote(conn, api.exporter_client(conn, sid), sid, user["id"])
        conn.commit()
    return _money_action(sid, go, "Quote created and finalised in Stripe")


@router.post("/ui/shipments/{sid}/accept")
def ui_accept(sid: str, terms_hash: str = Form(...), user=Depends(_ui_user),
              conn=Depends(get_conn)):
    from app import api
    from app.billing import money_path

    def go():
        money_path.accept(conn, api.exporter_client(conn, sid), sid, user["id"], terms_hash)
        conn.commit()
    return _money_action(sid, go, "Terms accepted; draft invoice created")


@router.post("/ui/shipments/{sid}/deposit")
def ui_deposit(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    from app import api
    from app.billing import money_path

    def go():
        r = money_path.deposit_session(conn, api.exporter_client(conn, sid), sid, user["id"])
        conn.commit()
        return RedirectResponse(r["url"], status_code=303)     # Stripe-hosted Checkout
    return _money_action(sid, go, "")



@router.post("/ui/shipments/{sid}/finalise")
def ui_finalise(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    """Admin: end the review window now (demo shortcut, audited) and finalise + send."""
    if user["party"] != "admin":
        return _back(sid, "only an admin can end the review window", ok=False)
    from app import api
    from app.billing import finalise

    def go():
        r = finalise.finalise(conn, api.exporter_client(conn, sid), sid, f"user:{user['id']}",
                              end_window_now=True)
        conn.commit()
        return _back(sid, f"Invoice {r['number'] or r['invoice_id']} finalised and sent: "
                     f"{finalise.money(r['total_minor'])} due")
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/replay")
def ui_replay(sid: str, scenario: str = Form(..., max_length=20), user=Depends(_ui_user),
              conn=Depends(get_conn)):
    from app.demo import replay as rp
    try:
        r = rp.replay(conn, user, sid, scenario)
    except rp.ReplayError as e:
        conn.rollback()
        return _back(sid, f"Replay refused: {e.message}", ok=False)
    return _back(sid, f"Replayed {r['scenario']}: {len(r['scans'])} scans, {r['stored']} logger "
                 "records stored. Run the final verification next.")


def _usd_minor(amount: str) -> int:
    """'4600' or '4600.50' -> cents. Raises ValueError with a readable message."""
    import re as _re
    a = (amount or "").strip().replace(",", "")
    if not _re.fullmatch(r"\d{1,9}(\.\d{1,2})?", a):
        raise ValueError("amount must look like 100 or 100.50")
    whole, _, frac = a.partition(".")
    return int(whole) * 100 + int((frac + "00")[:2])


@router.post("/ui/shipments/{sid}/query")
def ui_query(sid: str, reason: str = Form(..., max_length=2000),
             proposed: str = Form("", max_length=20), airline_claim: bool = Form(False),
             user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.billing import finalise
    try:
        minor = _usd_minor(proposed) if proposed.strip() else None
    except ValueError as e:
        return _back(sid, str(e), ok=False)

    def go():
        r = finalise.raise_query(conn, sid, user["id"], reason, proposed_balance_minor=minor,
                                 airline_claim=airline_claim)
        conn.commit()
        return _back(sid, "Formal query raised; finalisation paused for manual review" + (
            f". Your proposed balance of {finalise.money(minor)} is waiting for the other party"
            if r["offer"] else ""))
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/offer")
def ui_offer(sid: str, balance: str = Form(..., max_length=20),
             reason: str = Form(..., max_length=280), airline_claim: bool = Form(False),
             user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.billing import finalise, negotiation
    try:
        minor = _usd_minor(balance)
    except ValueError as e:
        return _back(sid, str(e), ok=False)

    def go():
        negotiation.make_offer(conn, sid, user["id"], minor, reason, airline_claim)
        conn.commit()
        return _back(sid, f"Offer of {finalise.money(minor)} sent; waiting for the other party")
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/offer/{oid}/accept")
def ui_accept_offer(sid: str, oid: str, balance_minor: int = Form(..., ge=0),
                    basis_hash: str = Form(..., max_length=64), user=Depends(_ui_user),
                    conn=Depends(get_conn)):
    from app import api
    from app.billing import finalise, negotiation

    def go():
        try:
            r = negotiation.accept(conn, sid, user["id"], oid, balance_minor, basis_hash)
        finally:
            conn.commit()                      # keeps an 'outdated' outcome if one was recorded
        inv = finalise.finalise(conn, api.exporter_client(conn, sid), sid, f"user:{user['id']}")
        conn.commit()
        return _back(sid, f"Settlement agreed at {finalise.money(r['balance_minor'])}; invoice "
                     f"finalised and sent: {finalise.money(r['balance_minor'])} due"
                     if inv.get("status") != "already_finalised" else
                     f"Settlement agreed at {finalise.money(r['balance_minor'])}; the invoice "
                     "is already issued")
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/offer/{oid}/withdraw")
def ui_withdraw_offer(sid: str, oid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.billing import negotiation

    def go():
        negotiation.withdraw(conn, sid, user["id"], oid)
        conn.commit()
    return _money_action(sid, go, "Offer withdrawn")


@router.post("/ui/shipments/{sid}/message")
def ui_message(sid: str, body: str = Form(..., max_length=2000), user=Depends(_ui_user),
               conn=Depends(get_conn)):
    from app.billing import negotiation

    def go():
        negotiation.post_message(conn, sid, user["id"], body)
        conn.commit()
    return _money_action(sid, go, "Message posted")


@router.post("/ui/shipments/{sid}/issue")
def ui_issue(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    """Retry issuing after both sign-offs (e.g. Stripe was briefly unreachable)."""
    from app import api
    from app.billing import finalise
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None:
        raise HTTPException(404)
    if user["party"] != "admin" and user["org_id"] not in (s["exporter_id"], s["importer_id"]):
        return _back(sid, "only this shipment's parties can issue the invoice", ok=False)
    if s["state"] != "MANUAL_REVIEW":
        return _back(sid, "nothing to issue in this state", ok=False)

    def go():
        inv = finalise.finalise(conn, api.exporter_client(conn, sid), sid, f"user:{user['id']}")
        conn.commit()
        return _back(sid, f"Invoice finalised and sent: {finalise.money(inv['total_minor'])} due")
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/signoff")
def ui_signoff(sid: str, basis_hash: str = Form(..., max_length=64),
               amount_minor: int = Form(..., ge=0), note: str = Form("", max_length=2000),
               user=Depends(_ui_user), conn=Depends(get_conn)):
    from app import api
    from app.billing import finalise

    def go():
        r = finalise.sign_off(conn, sid, user["id"], basis_hash, amount_minor, note)
        conn.commit()
        if not r["both_signed"]:
            return _back(sid, f"Signed off as {r['party']}; waiting for the other party")
        inv = finalise.finalise(conn, api.exporter_client(conn, sid), sid, f"user:{user['id']}")
        conn.commit()
        return _back(sid, f"Both parties signed off; invoice finalised and sent: "
                     f"{finalise.money(inv['total_minor'])} due")
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/seller-adjustment")
def ui_seller_adjustment(sid: str, amount: str = Form(..., max_length=20),
                         reason: str = Form(..., max_length=300), user=Depends(_ui_user),
                         conn=Depends(get_conn)):
    from app.billing import finalise
    try:
        minor = _usd_minor(amount)
    except ValueError as e:
        return _back(sid, str(e), ok=False)

    def go():
        r = finalise.seller_adjustment(conn, sid, user["id"], minor, reason)
        conn.commit()
        return _back(sid, f"Price reduced by {finalise.money(minor)}; new balance "
                     f"{finalise.money(r['total_minor'])}. Any earlier sign-offs must be "
                     "given again on the new amount.")
    return _money_action(sid, go, "")


@router.post("/ui/shipments/{sid}/explain")
def ui_explain(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.ai import explainer
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None or (user["party"] != "admin" and user["org_id"] not in
                     (s["exporter_id"], s["importer_id"])):
        raise HTTPException(404)
    r = explainer.explain(conn, sid, f"user:{user['id']}")
    conn.commit()
    if r["status"] == "pass":
        return _back(sid, "Explanation ready: every number in it matches the evidence")
    if r["status"] == "no_facts":
        return _back(sid, "Nothing to explain yet", ok=False)
    return _back(sid, "The written explanation did not pass the numbers check, so the facts are "
                 "shown as they are", ok=False)


@router.post("/ui/claims/{cid}/draft")
def ui_claim_draft(cid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    from app.claims import agent
    row = conn.execute("SELECT shipment_id FROM claims WHERE id = %s", (cid,)).fetchone()
    if row is None:
        raise HTTPException(404)
    try:
        r = agent.draft(conn, cid, user["id"])
        conn.commit()
    except agent.ClaimError as e:
        conn.rollback()
        return _back(row["shipment_id"], e.message, ok=False)
    msg = "Claim pack ready. Review the letter, fill in the amount and send it." + (
        "" if r["letter_source"] != "template" else
        " (The AI was unavailable, so a plain letter from the facts was used.)"
        if r.get("ai_unavailable") else
        " (The AI letter did not pass the checks, so a plain letter from the facts was used.)")
    return _back(row["shipment_id"], msg)


@router.post("/ui/claims/{cid}/send")
def ui_claim_send(cid: str, to_email: str = Form(..., max_length=254),
                  subject: str = Form(..., max_length=200), body: str = Form(..., max_length=8000),
                  user=Depends(_ui_user), conn=Depends(get_conn)):
    from app import api
    from app.claims import agent
    row = conn.execute("SELECT shipment_id FROM claims WHERE id = %s", (cid,)).fetchone()
    if row is None:
        raise HTTPException(404)
    try:
        agent.send(conn, cid, user["id"], to_email, subject, body)
        conn.commit()
    except agent.ClaimError as e:
        conn.rollback()
        return _back(row["shipment_id"], e.message, ok=False)
    api.send_meters(conn)
    return _back(row["shipment_id"], f"Claim sent to {to_email.strip()} with the evidence pack")


@router.post("/ui/shipments/{sid}/verify")
def ui_verify(sid: str, user=Depends(_ui_user), conn=Depends(get_conn)):
    """Admin runs the final verification (then rules) on a delivered shipment."""
    if user["party"] != "admin":
        return _back(sid, "only an admin can run the final verification", ok=False)
    from app import api
    from app.state_machine import TransitionError
    from app.verifier import service as vs
    st = conn.execute("SELECT state FROM shipments WHERE id = %s", (sid,)).fetchone()
    if st is None or st["state"] != "DELIVERED":
        return _back(sid, f"final verification runs on delivered shipments "
                     f"(state {st['state'] if st else 'unknown'})", ok=False)
    try:
        report, vid = vs.run(conn, sid, actor=f"user:{user['id']}")
    except TransitionError as e:
        conn.rollback()
        return _back(sid, f"verification not recorded: {e}", ok=False)
    conn.commit()
    if vid is None:
        return _back(sid, "not delivered yet: shown as a preview only", ok=False)
    msg = f"Verification {report.verdict}"
    if report.verdict == "pass":
        r = api._apply_rules(conn, sid)
        msg += "; settlement computed" if r.get("applied") else f"; rules: {r.get('reason')}"
    else:
        msg += ": sent to manual review"
    return _back(sid, msg, ok=report.verdict == "pass")
