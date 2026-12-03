import base64
import os
import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from app import audit, db
from app.web.routes import router as web_router

app = FastAPI(title="ColdProof")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")),
          name="static")
app.include_router(web_router)

# Until role sign-in lands (step 7), an optional shared password protects the portal when it is
# exposed through a tunnel for phone review. Set DASHBOARD_PASSWORD in .env to enable.
_OPEN_PATHS = {"/healthz"}


@app.middleware("http")
async def dashboard_password(request: Request, call_next):
    password = os.environ.get("DASHBOARD_PASSWORD")
    if not password or request.url.path in _OPEN_PATHS:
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
def audit_verify() -> dict:
    # TODO(step 7): restrict to admin once sign-in exists.
    with db.connect() as conn:
        check = audit.verify_chain(conn)
    return {"ok": check.ok, "entries": check.entries, "head": check.head,
            "bad_seq": check.bad_seq, "reason": check.reason}
