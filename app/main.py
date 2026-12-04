import base64
import os
import re
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from app import audit, auth, db
from app.api import router as api_router
from app.scans.routes import router as scan_router
from app.web.evidence import router as evidence_router
from app.web.routes import router as web_router

app = FastAPI(title="ColdProof")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")),
          name="static")
app.include_router(web_router)
app.include_router(api_router)
app.include_router(scan_router)
app.include_router(evidence_router)

# Until role sign-in lands (step 7), an optional shared password protects the portal when it is
# exposed through a tunnel for phone review. Set DASHBOARD_PASSWORD in .env to enable.
# /ingest/readings is open: loggers authenticate with signatures (see app/api.py).
# Stripe webhooks are open too: they authenticate with the Stripe signature header.
_OPEN_PATHS = {"/healthz", "/ingest/readings", "/webhooks/stripe/exporter"}
# The shared evidence page (/e/<token>) is reached from the Stripe invoice by people with no
# portal access; the 256-bit token is its access control. Static assets carry no data.
_OPEN_RE = re.compile(r"/e/[A-Za-z0-9_-]{1,64}(/(data\.json|records\.json|verify\.py))?"
                      r"|/static/[A-Za-z0-9_-]+\.(css|js)")


def gate_open(path: str) -> bool:
    """Paths the shared password never covers (exact shapes only: no '..', no prefixes)."""
    return path in _OPEN_PATHS or _OPEN_RE.fullmatch(path) is not None


MAX_INGEST_BYTES = 8 * 1024 * 1024     # ~10k envelopes at ~500 bytes, with headroom


@app.middleware("http")
async def ingest_body_limit(request: Request, call_next):
    """The open ingest endpoint refuses oversized bodies before parsing them."""
    if request.url.path == "/ingest/readings":
        try:
            size = int(request.headers.get("content-length", ""))
        except ValueError:
            return Response("Content-Length required", status_code=411)
        if size > MAX_INGEST_BYTES:
            return Response("Upload too large", status_code=413)
    return await call_next(request)


_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _origin_of(url: str) -> str:
    from urllib.parse import urlsplit
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""


@app.middleware("http")
async def same_origin_writes(request: Request, call_next):
    """CSRF: browsers send Origin (or Referer) on cross-site POSTs and re-send Basic
    credentials with them. A write whose Origin/Referer is another site is refused. Requests
    with neither header are not from a browser form (CLI, Stripe, loggers) and pass."""
    if request.method in _UNSAFE and request.url.path not in _OPEN_PATHS:
        src = request.headers.get("origin") or _origin_of(request.headers.get("referer", ""))
        if src and src != "null":
            host = request.headers.get("host", "").lower()
            allowed = {f"http://{host}", f"https://{host}",
                       _origin_of(os.environ.get("APP_BASE_URL", ""))}
            if src.lower() not in allowed:
                return Response("Cross-site request refused", status_code=403)
        elif src == "null":
            return Response("Cross-site request refused", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def dashboard_password(request: Request, call_next):
    password = os.environ.get("DASHBOARD_PASSWORD")
    if not password or gate_open(request.url.path):
        return await call_next(request)
    header = request.headers.get("authorization", "")
    ok = False
    if header.startswith("Basic "):
        try:
            _, _, given = base64.b64decode(header[6:]).decode().partition(":")
            ok = secrets.compare_digest(given.encode(), password.encode())
        except (ValueError, UnicodeDecodeError):
            ok = False
    if not ok:
        return Response("Authentication required", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="ColdProof"'})
    return await call_next(request)


@app.get("/healthz")
def healthz() -> dict:
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/admin/audit/verify")
def audit_verify(user=Depends(auth.require_party("admin"))) -> dict:
    with db.connect() as conn:
        check = audit.verify_chain(conn)
    return {"ok": check.ok, "entries": check.entries, "head": check.head,
            "bad_seq": check.bad_seq, "reason": check.reason}
