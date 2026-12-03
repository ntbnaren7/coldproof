"""Append-only, hash-chained audit ledger (rule 20).

One global chain. Each entry:
    payload_hash = sha256(canonical(payload))
    hash         = sha256(canonical({seq, shipment_id, actor, action, payload_hash, prev_hash, at_us}))
with prev_hash of seq 1 = sha256("genesis|audit"). Editing, deleting or reordering any row
breaks verify_chain(). Appends are serialised by a transaction-scoped advisory lock so seq is gapless.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.canonical import canonical_hash, sha256_hex

GENESIS_HASH = sha256_hex(b"genesis|audit")
_AUDIT_LOCK_KEY = 0x436F6C6450  # arbitrary constant, "ColdP"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _to_us(at: datetime) -> int:
    return (at - _EPOCH) // timedelta(microseconds=1)


def _entry_hash(seq: int, shipment_id: str | None, actor: str, action: str,
                payload_hash: str, prev_hash: str, at: datetime) -> str:
    return canonical_hash({
        "seq": seq, "shipment_id": shipment_id, "actor": actor, "action": action,
        "payload_hash": payload_hash, "prev_hash": prev_hash, "at_us": _to_us(at),
    })


def append(conn: psycopg.Connection, actor: str, action: str, payload: dict[str, Any],
           shipment_id: str | None = None) -> dict[str, Any]:
    payload_hash = canonical_hash(payload)  # also rejects floats before anything is written
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_AUDIT_LOCK_KEY,))
        last = conn.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        seq = last["seq"] + 1 if last else 1
        prev_hash = last["hash"] if last else GENESIS_HASH
        at = datetime.now(UTC)  # microsecond precision, same as timestamptz
        h = _entry_hash(seq, shipment_id, actor, action, payload_hash, prev_hash, at)
        conn.execute(
            "INSERT INTO audit_log (seq, shipment_id, actor, action, payload_json, payload_hash,"
            " prev_hash, hash, at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (seq, shipment_id, actor, action, Jsonb(payload), payload_hash, prev_hash, h, at),
        )
    return {"seq": seq, "hash": h, "prev_hash": prev_hash, "at": at}


@dataclass
class ChainCheck:
    ok: bool
    entries: int
    head: str
    bad_seq: int | None = None
    reason: str | None = None


def verify_chain(conn: psycopg.Connection) -> ChainCheck:
    prev_hash = GENESIS_HASH
    expected_seq = 1
    n = 0
    for row in conn.execute("SELECT * FROM audit_log ORDER BY seq"):
        n += 1
        seq = row["seq"]
        if seq != expected_seq:
            return ChainCheck(False, n, prev_hash, seq, f"expected seq {expected_seq}, found {seq}")
        if row["prev_hash"] != prev_hash:
            return ChainCheck(False, n, prev_hash, seq, "prev_hash does not match previous entry")
        if canonical_hash(row["payload_json"]) != row["payload_hash"]:
            return ChainCheck(False, n, prev_hash, seq, "payload does not match payload_hash")
        h = _entry_hash(seq, row["shipment_id"], row["actor"], row["action"],
                        row["payload_hash"], row["prev_hash"], row["at"])
        if h != row["hash"]:
            return ChainCheck(False, n, prev_hash, seq, "entry hash mismatch")
        prev_hash = h
        expected_seq += 1
    return ChainCheck(True, n, prev_hash)
