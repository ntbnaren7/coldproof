"""JSON API for loggers, pairing and verification (HANDOFF 14).

Auth until role sign-in (step 7): device registration, pairing and verify sit behind the
portal password like every page. /ingest/readings is open on purpose: a logger authenticates
with its signatures, and only records signed by a registered, active key paired to the shipment
are ever stored.
"""

from collections.abc import Iterator
from typing import Any, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import db
from app.ingest import readings as ingest_mod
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
def register_device(body: DeviceIn, conn=Depends(get_conn)):
    # TODO(step 7): admin only.
    try:
        row, created = ingest_mod.register_device(conn, body.device_id, body.public_key_pem,
                                                  actor="user:usr_admin")
    except ingest_mod.IngestError as e:
        return _err(e)
    conn.commit()
    return JSONResponse({"device_id": row["id"], "status": row["status"], "created": created},
                        status_code=201 if created else 200)


@router.post("/devices/{device_id}/revoke")
def revoke_device(device_id: str, body: RevokeIn, conn=Depends(get_conn)):
    try:
        row = ingest_mod.revoke_device(conn, device_id, "user:usr_admin", body.reason)
    except ingest_mod.IngestError as e:
        return _err(e)
    conn.commit()
    return {"device_id": row["id"], "status": row["status"]}


@router.post("/shipments/{shipment_id}/devices", status_code=201)
def pair_device(shipment_id: str, body: PairIn, conn=Depends(get_conn)):
    # TODO(step 7): the shipment's exporter only.
    try:
        row = ingest_mod.pair_device(conn, shipment_id, body.device_id, body.position,
                                     actor="user:usr_exporter")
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
def verify_shipment(shipment_id: str, conn=Depends(get_conn)):
    # TODO(step 7): job / admin only.
    try:
        report, vid = verifier.run(conn, shipment_id, actor="job:verifier")
    except verifier.NotFound:
        raise HTTPException(404, "shipment not found") from None
    conn.commit()
    return {"verification_id": vid, **report.as_dict()}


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
