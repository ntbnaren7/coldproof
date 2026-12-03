from fastapi import FastAPI

from app import audit, db

app = FastAPI(title="ColdProof")


@app.get("/healthz")
def healthz() -> dict:
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/admin/audit/verify")
def audit_verify() -> dict:
    # TODO(step 4): restrict to admin once sign-in exists.
    with db.connect() as conn:
        check = audit.verify_chain(conn)
    return {"ok": check.ok, "entries": check.entries, "head": check.head,
            "bad_seq": check.bad_seq, "reason": check.reason}
