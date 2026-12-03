"""Logger record format and offline chain verification (HANDOFF 8.2).

A record is exactly these fields (canonical JSON, integers only):

    {"device_id", "shipment_id", "seq", "ts", "type", "temp_mC", "challenge_code", "prev_hash"}

    hash = sha256(canonical(record))
    sig  = ECDSA_P256_SHA256(device_key, canonical(record))     (DER, base64)
    seq 0: prev_hash = sha256("genesis|" + shipment_id + "|" + device_id)

The genesis binding means a clean log cannot be replayed on another shipment or device.
`verify` re-checks everything from the records and the device's public key alone, so any party
(or a judge) can re-verify a log without trusting us. It reports every problem it finds; the
server verifier (step 4) decides severity.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec

from app import crypto
from app.canonical import CanonicalError, canonical, sha256_hex

FIELDS = ("device_id", "shipment_id", "seq", "ts", "type", "temp_mC", "challenge_code",
          "prev_hash")
TYPES = ("reading", "checkpoint")
TEMP_MIN_MC, TEMP_MAX_MC = -80_000, 80_000     # physically sane probe range


ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")      # no '|', '/', '\', '.': unambiguous + path-safe
MAX_INT = 2**53 - 1                             # fits Postgres bigint and JavaScript numbers
HASH_RE = re.compile(r"[0-9a-f]{64}")


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def genesis_hash(shipment_id: str, device_id: str) -> str:
    # IDs are restricted to ID_RE, so the '|'-joined string is unambiguous.
    if not (valid_id(shipment_id) and valid_id(device_id)):
        raise ValueError(f"ids must match {ID_RE.pattern}")
    return sha256_hex(f"genesis|{shipment_id}|{device_id}".encode())


def record_hash(record: dict[str, Any]) -> str:
    return sha256_hex(canonical(record))


def validate_record(record: Any) -> list[str]:
    """Shape checks. Returns problems (empty = well-formed)."""
    if not isinstance(record, dict):
        return ["record is not an object"]
    errs = []
    if set(record) != set(FIELDS):
        errs.append(f"fields must be exactly {sorted(FIELDS)}")
        return errs
    for k in ("device_id", "shipment_id"):
        if not valid_id(record[k]):
            errs.append(f"{k} must match {ID_RE.pattern}")
    if not (isinstance(record["prev_hash"], str) and HASH_RE.fullmatch(record["prev_hash"])):
        errs.append("prev_hash must be 64 lowercase hex characters")
    for k in ("seq", "ts"):
        if not isinstance(record[k], int) or isinstance(record[k], bool) \
                or not 0 <= record[k] <= MAX_INT:
            errs.append(f"{k} must be an integer in 0..{MAX_INT}")
    if record["type"] not in TYPES:
        errs.append(f"type must be one of {TYPES}")
    t = record["temp_mC"]
    if not isinstance(t, int) or isinstance(t, bool) or not TEMP_MIN_MC <= t <= TEMP_MAX_MC:
        errs.append("temp_mC must be an integer in millidegrees within -80..80 C")
    code = record["challenge_code"]
    if record["type"] == "checkpoint" and not (isinstance(code, str) and code):
        errs.append("checkpoint records must carry a challenge_code")
    if record["type"] == "reading" and code is not None:
        errs.append("reading records must not carry a challenge_code")
    try:
        canonical(record)
    except CanonicalError as e:
        errs.append(str(e))
    return errs


def make_record(*, device_id: str, shipment_id: str, seq: int, ts: int, type: str,
                temp_mC: int, prev_hash: str, challenge_code: str | None = None) -> dict:
    rec = {"device_id": device_id, "shipment_id": shipment_id, "seq": seq, "ts": ts,
           "type": type, "temp_mC": temp_mC, "challenge_code": challenge_code,
           "prev_hash": prev_hash}
    errs = validate_record(rec)
    if errs:
        raise ValueError("; ".join(errs))
    return rec


def seal(record: dict, key: ec.EllipticCurvePrivateKey) -> dict:
    """Signed envelope as stored and uploaded: {record, hash, sig}."""
    data = canonical(record)
    return {"record": record, "hash": sha256_hex(data), "sig": crypto.sign(key, data)}


@dataclass(frozen=True)
class Problem:
    seq: int | None        # seq claimed by the record (None if unreadable)
    index: int             # position in the submitted list
    code: str              # bad_shape | bad_hash | bad_signature | genesis_mismatch |
                           # broken_link | seq_gap | seq_repeat | seq_backwards |
                           # wrong_shipment | wrong_device | ts_backwards | empty
    detail: str


@dataclass
class ChainResult:
    ok: bool
    records: int
    head: str | None
    problems: list[Problem] = field(default_factory=list)

    def codes(self) -> set[str]:
        return {p.code for p in self.problems}


def verify(envelopes: list[dict], public_key: str | ec.EllipticCurvePublicKey, *,
           shipment_id: str, device_id: str) -> ChainResult:
    """Verify a full chain from seq 0 in submitted order. Never trusts stored hashes."""
    pem = public_key if isinstance(public_key, str) else None
    pub = crypto.load_public(public_key) if pem else public_key
    problems: list[Problem] = []
    if not (valid_id(shipment_id) and valid_id(device_id)):
        return ChainResult(False, len(envelopes or []), None,
                           [Problem(None, 0, "bad_shape", "expected shipment/device id is invalid")])
    if not envelopes:
        return ChainResult(False, 0, None, [Problem(None, 0, "empty", "no records")])

    prev_hash: str | None = None
    prev_seq: int | None = None
    prev_ts: int | None = None
    for i, env in enumerate(envelopes):
        rec = env.get("record") if isinstance(env, dict) else None
        shape = validate_record(rec)
        if shape:
            problems.append(Problem(None, i, "bad_shape", "; ".join(shape)))
            prev_hash, prev_seq = None, None
            continue
        seq = rec["seq"]
        data = canonical(rec)
        h = sha256_hex(data)

        if rec["shipment_id"] != shipment_id:
            problems.append(Problem(seq, i, "wrong_shipment",
                                    f"record is for {rec['shipment_id']!r}"))
        if rec["device_id"] != device_id:
            problems.append(Problem(seq, i, "wrong_device", f"record is from {rec['device_id']!r}"))
        if env.get("hash") != h:
            problems.append(Problem(seq, i, "bad_hash", "stored hash does not match record"))
        sig = str(env.get("sig", ""))
        if not (crypto.verify_pem_cached(pem, data, sig) if pem else crypto.verify(pub, data, sig)):
            problems.append(Problem(seq, i, "bad_signature", "signature invalid for device key"))

        if i == 0:
            if seq != 0:
                problems.append(Problem(seq, i, "seq_gap", "chain does not start at seq 0"))
            elif rec["prev_hash"] != genesis_hash(shipment_id, device_id):
                problems.append(Problem(seq, i, "genesis_mismatch",
                                        "genesis not bound to this shipment and device"))
        else:
            if prev_seq is not None:
                if seq == prev_seq:
                    problems.append(Problem(seq, i, "seq_repeat", f"seq {seq} repeated"))
                elif seq < prev_seq:
                    problems.append(Problem(seq, i, "seq_backwards", f"seq {seq} after {prev_seq}"))
                elif seq != prev_seq + 1:
                    problems.append(Problem(seq, i, "seq_gap",
                                            f"seq jumps {prev_seq} -> {seq}"))
            if rec["prev_hash"] != prev_hash:
                problems.append(Problem(seq, i, "broken_link",
                                        "prev_hash does not match the previous record"))
            if prev_ts is not None and rec["ts"] < prev_ts:
                problems.append(Problem(seq, i, "ts_backwards", "logger clock went backwards"))
        prev_hash, prev_seq, prev_ts = h, seq, rec["ts"]

    return ChainResult(not problems, len(envelopes), prev_hash, problems)
