"""Role sign-in (HANDOFF 9.3 step 1, G13). Simple and strict.

* Passwords: scrypt (n=2**14, r=8, p=1) with a per-user salt; compared in constant time.
* Session: a signed cookie `cp_session = user_id.expiry.hmac` (HMAC-SHA256 with SECRET_KEY),
  HttpOnly, SameSite=Lax, Secure on https. Expires after SESSION_S. No server-side state, so
  revocation = change SECRET_KEY (fine for a demo; production uses a session table).
* Every write route asks for a party (`require_party`) and checks the user's organisation
  against the shipment itself (in the module that owns the action).
"""

import base64
import hashlib
import hmac
import os
import secrets
import time
from typing import Any

import psycopg
from fastapi import Depends, HTTPException, Request

from app import db

COOKIE = "cp_session"
SESSION_S = 12 * 3600
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def check_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        hashlib.scrypt(b"x", salt=b"0" * 16, **_SCRYPT)       # same cost on unknown users
        return False
    _, salt_b64, dk_b64 = stored.split("$", 2)
    dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), **_SCRYPT)
    return hmac.compare_digest(dk, base64.b64decode(dk_b64))


def _key() -> bytes:
    k = os.environ.get("SECRET_KEY", "")
    if len(k) < 32 or k == "change-me":
        raise RuntimeError("SECRET_KEY must be set (32+ random characters) to sign sessions")
    return k.encode()


def make_session(user_id: str, now: int | None = None) -> str:
    exp = (now or int(time.time())) + SESSION_S
    msg = f"{user_id}.{exp}"
    sig = hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}.{sig}"


def read_session(value: str | None, now: int | None = None) -> str | None:
    if not value or value.count(".") < 2:
        return None
    msg, _, sig = value.rpartition(".")
    try:
        good = hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()
    except RuntimeError:
        return None
    if not hmac.compare_digest(sig, good):
        return None
    user_id, _, exp = msg.rpartition(".")
    if not exp.isdigit() or int(exp) < (now or int(time.time())):
        return None
    return user_id


def authenticate(conn: psycopg.Connection, email: str, password: str) -> dict | None:
    u = conn.execute("SELECT * FROM users WHERE lower(email) = lower(%s)",
                     (email.strip()[:200],)).fetchone()
    if not check_password(password, u["password_hash"] if u else None):
        return None
    return u


def current_user(request: Request) -> dict | None:
    uid = read_session(request.cookies.get(COOKIE))
    if not uid:
        return None
    with db.connect() as conn:
        return conn.execute("SELECT id, email, party, org_id FROM users WHERE id = %s",
                            (uid,)).fetchone()


def require_user(request: Request) -> dict:
    u = current_user(request)
    if u is None:
        raise HTTPException(401, "sign in first")
    return u


def require_party(*parties: str):
    def dep(user: dict = Depends(require_user)) -> dict:
        if user["party"] not in parties:
            raise HTTPException(403, f"this needs a {' or '.join(parties)} account")
        return user
    return dep


def cookie_kwargs(request: Request) -> dict[str, Any]:
    # Behind the Cloudflare tunnel the app sees http; the visitor's scheme is in these headers.
    https = request.url.scheme == "https" or \
        request.headers.get("x-forwarded-proto", "") == "https" or \
        '"scheme":"https"' in request.headers.get("cf-visitor", "").replace(" ", "")
    return {"httponly": True, "samesite": "lax", "secure": https, "max_age": SESSION_S,
            "path": "/"}
