"""Logger ingest: register devices, pair them to shipments, accept signed records (HANDOFF 14).

The door rule (rule 11): a record is stored only if it is well-formed, names this shipment and
device, its hash matches its content and its signature verifies with the registered, active
device key that is paired to the shipment. A batch with any record that fails is refused as a
whole (nothing stored) and the attempt is kept in `ingest_rejections`.

Linking, sequence, gaps and timing are NOT judged here: a battery gap is a fact for the verifier
and the gap rule, not a reason to refuse evidence. Uploads are idempotent (the logger re-sends
its whole file); the same seq with a different validly signed record is equivocation and is
kept in `reading_conflicts` for the verifier to fail.
"""

import json
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app import audit, chain, crypto
from app.canonical import CanonicalError, canonical, sha256_hex

MAX_BATCH = 10_000              # 34 days at a 5-minute interval
POSITIONS = ("core", "top")
PAIRABLE_STATES = ("DRAFT", "TERMS_PROPOSED", "TERMS_APPROVED", "QUOTED", "ACCEPTED",
                   "DEPOSIT_PAID")


class IngestError(Exception):
    def __init__(self, status: int, message: str, problems: list[dict] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.problems = problems or []


# --- devices ------------------------------------------------------------------------------

def register_device(conn: psycopg.Connection, device_id: str, public_key_pem: str,
                    actor: str) -> tuple[dict, bool]:
    """Returns (device, created). Same id + same key is a no-op; a different key is refused."""
    if not chain.valid_id(device_id):
        raise IngestError(422, f"device_id must match {chain.ID_RE.pattern}")
    try:
        key = crypto.load_public(public_key_pem)
    except crypto.InvalidKey as e:
        raise IngestError(422, f"public key rejected: {e}") from e
    pem = crypto.public_key_pem(key)        # normalised form; private keys never reach us (rule 16)
    with conn.transaction():
        row = conn.execute("SELECT * FROM devices WHERE id = %s FOR UPDATE",
                           (device_id,)).fetchone()
        if row:
            if row["public_key_pem"] != pem:
                raise IngestError(409, "device id already registered with a different key")
            return row, False
        row = conn.execute("INSERT INTO devices (id, public_key_pem) VALUES (%s, %s)"
                           " ON CONFLICT (id) DO NOTHING RETURNING *", (device_id, pem)).fetchone()
        if row is None:            # registered concurrently: same rule as above
            row = conn.execute("SELECT * FROM devices WHERE id = %s", (device_id,)).fetchone()
            if row["public_key_pem"] != pem:
                raise IngestError(409, "device id already registered with a different key")
            return row, False
        audit.append(conn, actor, "device.registered",
                     {"device_id": device_id, "key_sha256": sha256_hex(pem.encode())})
    return row, True


def revoke_device(conn: psycopg.Connection, device_id: str, actor: str, reason: str) -> dict:
    with conn.transaction():
        row = conn.execute("SELECT * FROM devices WHERE id = %s FOR UPDATE",
                           (device_id,)).fetchone()
        if row is None:
            raise IngestError(404, "device not found")
        if row["status"] == "revoked":
            return row
        row = conn.execute("UPDATE devices SET status = 'revoked', revoked_at = now()"
                           " WHERE id = %s RETURNING *", (device_id,)).fetchone()
        audit.append(conn, actor, "device.revoked", {"device_id": device_id, "reason": reason[:200]})
    return row


def pair_device(conn: psycopg.Connection, shipment_id: str, device_id: str, position: str,
                actor: str) -> dict:
    if position not in POSITIONS:
        raise IngestError(422, f"position must be one of {POSITIONS}")
    with conn.transaction():
        s = conn.execute("SELECT id, state FROM shipments WHERE id = %s FOR UPDATE",
                         (shipment_id,)).fetchone()
        if s is None:
            raise IngestError(404, "shipment not found")
        d = conn.execute("SELECT * FROM devices WHERE id = %s", (device_id,)).fetchone()
        if d is None:
            raise IngestError(404, "device not registered")
        if d["status"] != "active":
            raise IngestError(409, "device is revoked")
        if s["state"] not in PAIRABLE_STATES:
            raise IngestError(409, f"loggers can only be paired before dispatch (state {s['state']})")
        existing = conn.execute("SELECT * FROM shipment_devices WHERE shipment_id = %s",
                                (shipment_id,)).fetchall()
        for e in existing:
            if e["device_id"] == device_id:
                if e["position"] == position:
                    return e
                raise IngestError(409, f"device already paired as {e['position']}")
            if e["position"] == position:
                raise IngestError(409, f"position {position} already has {e['device_id']}")
        row = conn.execute("INSERT INTO shipment_devices (shipment_id, device_id, position)"
                           " VALUES (%s, %s, %s) RETURNING *",
                           (shipment_id, device_id, position)).fetchone()
        audit.append(conn, actor, "device.paired", {"device_id": device_id, "position": position},
                     shipment_id=shipment_id)
    return row


# --- readings -----------------------------------------------------------------------------

# Once the final verification has run, the evidence is closed.
CLOSED_STATES = ("VERIFIED", "MANUAL_REVIEW", "IN_REVIEW_WINDOW", "FINALISED", "SETTLED",
                 "CANCELLED")
MAX_PROBLEMS = 20      # stop checking a hostile batch early


def _authorised_device(conn: psycopg.Connection, shipment_id: str, device_id: str,
                       lock: bool = False) -> dict:
    """The device row if it may upload to this shipment. One generic answer for every refusal,
    so the open endpoint does not reveal which shipment or device ids exist."""
    row = conn.execute(
        "SELECT d.*, s.state AS shipment_state FROM shipment_devices sd"
        " JOIN devices d ON d.id = sd.device_id JOIN shipments s ON s.id = sd.shipment_id"
        " WHERE sd.shipment_id = %s AND sd.device_id = %s"
        + (" FOR SHARE OF d" if lock else ""), (shipment_id, device_id)).fetchone()
    if row is None or row["status"] != "active":
        raise IngestError(403, "device is not an active logger paired to this shipment")
    if row["shipment_state"] in CLOSED_STATES:
        raise IngestError(409, "evidence is closed: the shipment was already verified")
    return row


@dataclass
class IngestResult:
    stored: int = 0
    duplicates: int = 0
    conflicts: list[int] = field(default_factory=list)
    head_seq: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"stored": self.stored, "duplicates": self.duplicates,
                "conflicts": self.conflicts, "head_seq": self.head_seq}


def batch_hash(envelopes: list[Any]) -> str:
    """Hash of what was offered, for the rejection record (tolerates non-canonical junk)."""
    return sha256_hex(json.dumps(envelopes, sort_keys=True, default=str).encode())


def check_envelope(env: Any, pub, shipment_id: str, device_id: str) -> str | None:
    """None if the envelope may be stored, else the reason."""
    if not isinstance(env, dict) or set(env) != {"record", "hash", "sig"}:
        return "bad_shape: envelope must be exactly {record, hash, sig}"
    shape = chain.validate_record(env["record"])
    if shape:
        return "bad_shape: " + "; ".join(shape)
    rec = env["record"]
    if rec["shipment_id"] != shipment_id:
        return f"wrong_shipment: record is for {rec['shipment_id']!r}"
    if rec["device_id"] != device_id:
        return f"wrong_device: record is from {rec['device_id']!r}"
    if not isinstance(env["hash"], str) or not isinstance(env["sig"], str):
        return "bad_shape: hash and sig must be strings"
    data = canonical(rec)
    if env["hash"] != sha256_hex(data):
        return "bad_hash: stored hash does not match the record"
    if not crypto.verify(pub, data, env["sig"]):
        return "bad_signature: signature invalid for the registered device key"
    return None


def ingest(conn: psycopg.Connection, shipment_id: Any, device_id: Any, envelopes: Any,
           actor: str | None = None) -> IngestResult:
    if not (chain.valid_id(shipment_id) and chain.valid_id(device_id)):
        raise IngestError(422, f"shipment_id and device_id must match {chain.ID_RE.pattern}")
    if not isinstance(envelopes, list) or not envelopes:
        raise IngestError(422, "envelopes must be a non-empty list")
    if len(envelopes) > MAX_BATCH:
        raise IngestError(413, f"at most {MAX_BATCH} records per upload")
    actor = actor or f"logger:{device_id}"

    d = _authorised_device(conn, shipment_id, device_id)
    pub = crypto.load_public(d["public_key_pem"])

    problems = []
    genuine = False      # does any refused batch contain a record the device really signed?
    for i, env in enumerate(envelopes):
        try:
            reason = check_envelope(env, pub, shipment_id, device_id)
        except CanonicalError as e:
            reason = f"bad_shape: {e}"
        if reason is None:
            genuine = True
        if reason:
            if len(problems) >= MAX_PROBLEMS:
                break
            seq = env.get("record", {}).get("seq") if isinstance(env, dict) and \
                isinstance(env.get("record"), dict) else None
            problems.append({"index": i, "seq": seq if isinstance(seq, int) else None,
                             "code": reason.split(":", 1)[0], "detail": reason})
    if problems and not genuine:
        # Nothing in it was signed by this logger: noise from anyone on the internet. Refuse it
        # without writing anything, so outsiders cannot make a party look like a tamperer.
        raise IngestError(422, "record(s) refused; nothing stored", problems)
    if problems:
        with conn.transaction():
            # The same refused batch sent again is recorded once (no growth from replays).
            cur = conn.execute(
                "INSERT INTO ingest_rejections (shipment_id, device_id, batch_sha256, records,"
                " problems_json) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (shipment_id, device_id, batch_hash(envelopes), len(envelopes), Jsonb(problems)))
            if cur.rowcount:
                audit.append(conn, actor, "readings.rejected",
                             {"device_id": device_id, "records": len(envelopes),
                              "problems": len(problems),
                              "codes": sorted({p["code"] for p in problems})},
                             shipment_id=shipment_id)
        raise IngestError(422, "record(s) refused; nothing stored", problems)

    result = IngestResult()
    with conn.transaction():
        # One writer per (shipment, device) chain at a time.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                     (f"readings|{shipment_id}|{device_id}",))
        _authorised_device(conn, shipment_id, device_id, lock=True)   # no revoke/verify race
        existing = {r["seq"]: r["hash"] for r in conn.execute(
            "SELECT seq, hash FROM readings WHERE shipment_id = %s AND device_id = %s",
            (shipment_id, device_id))}
        new: list[dict] = []
        for env in sorted(envelopes, key=lambda e: e["record"]["seq"]):
            rec, h = env["record"], env["hash"]
            have = existing.get(rec["seq"])
            if have == h:
                result.duplicates += 1
                continue
            if have is not None:
                cur = conn.execute(
                    "INSERT INTO reading_conflicts (shipment_id, device_id, seq, stored_hash,"
                    " offered_hash, raw_bytes) VALUES (%s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    (shipment_id, device_id, rec["seq"], have, h, canonical(env)))
                if cur.rowcount:
                    result.conflicts.append(rec["seq"])
                continue
            conn.execute(
                "INSERT INTO readings (shipment_id, device_id, seq, ts, type, temp_mc,"
                " challenge_code, prev_hash, hash, sig, raw_bytes)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (shipment_id, device_id, rec["seq"], rec["ts"], rec["type"], rec["temp_mC"],
                 rec["challenge_code"], rec["prev_hash"], h, env["sig"], canonical(env)))
            existing[rec["seq"]] = h
            new.append(env)
        result.stored = len(new)
        result.head_seq = max(existing) if existing else None
        if new or result.conflicts:
            # The ledger remembers exactly which records were accepted, so a later deletion
            # of stored rows (by anyone, including us) is caught by the verifier.
            audit.append(conn, actor, "readings.ingested", {
                "device_id": device_id,
                "stored": len(new),
                "seqs": [e["record"]["seq"] for e in new],
                "hashes_sha256": sha256_hex("\n".join(e["hash"] for e in new).encode()),
                "duplicates": result.duplicates,
                "conflict_seqs": result.conflicts,
            }, shipment_id=shipment_id)
    return result
