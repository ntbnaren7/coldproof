#!/usr/bin/env python3
"""Check a ColdProof signed temperature log yourself, without trusting ColdProof.

    pip install cryptography
    python verify.py records.json

records.json is downloaded from the shipment's evidence page. For every logger it checks:
  1. each record's hash is sha256 of its canonical JSON (sorted keys, no spaces, UTF-8),
  2. each signature is a valid ECDSA P-256 / SHA-256 signature by that logger's public key,
  3. the chain: record 0 links to sha256("genesis|<shipment>|<logger>"), every later record
     links to the hash of the one before, sequence numbers run 0, 1, 2 ... with none missing,
  4. every record names this shipment and this logger,
  5. each scan's one-time code is signed into the chain at the position the scan names,
  6. the frozen terms hash to the published terms fingerprint,
  7. all four scans are present,
  8. no two scans carry the same photo (a reused photo is not proof of a handover).
It prints each logger's key fingerprint. The same fingerprint is printed on the Stripe
invoice when it is issued, so a log re-signed later with a different key would not match.
Then it prints the temperature range seen and the time spent outside the agreed range.
If ColdProof itself held the shipment for manual review (for checks that need data outside
this file: a photo reused from another shipment, location against the airport, the airline's
record), the checker prints those reasons and does not say VERIFIED. That part of the file is
not signed, so it can only ever make the result stricter, never pass a bad log.
Exit code 0 = everything verified, 1 = something did not, 3 = the signed log is intact but
ColdProof held the shipment for review.

This file is self-contained on purpose: it shares no code with the ColdProof server.
"""

import base64
import hashlib
import json
import sys

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sha256_hex(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


SCANS = ("dispatch", "handover", "collection", "delivery")


def safe(v, n: int = 120) -> str:
    """Text from the file, printed without control characters (no faked terminal output)."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(v))[:n]


def key_fingerprint(pem: str):
    key = serialization.load_pem_public_key(pem.encode())
    der = key.public_bytes(serialization.Encoding.DER,
                           serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, sha256_hex(der)


def check_device(sid: str, dev: dict) -> tuple[list[str], list[dict]]:
    problems = []
    key, _ = key_fingerprint(dev["public_key_pem"])
    prev = sha256_hex(f"genesis|{sid}|{dev['device_id']}".encode())
    records = []
    for i, env in enumerate(dev["envelopes"]):
        rec = env["record"]
        data = canonical(rec)
        where = f"{safe(dev['device_id'])} record {i}"
        if rec.get("seq") != i:
            problems.append(f"{where}: sequence is {safe(rec.get('seq'))}, expected {i}")
        if rec.get("shipment_id") != sid or rec.get("device_id") != dev["device_id"]:
            problems.append(f"{where}: names another shipment or logger")
        if env["hash"] != sha256_hex(data):
            problems.append(f"{where}: hash does not match the record")
        try:
            key.verify(base64.b64decode(env["sig"]), data, ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError, TypeError):
            problems.append(f"{where}: signature is not valid for this logger's key")
        if rec.get("prev_hash") != prev:
            problems.append(f"{where}: chain broken (does not link to the record before)")
        prev = env["hash"]
        records.append(rec)
    if not records:
        problems.append(f"{safe(dev['device_id'])}: no signed records")
    return problems, records


def main(path: str) -> int:
    with open(path, encoding="utf-8") as f:
        ev = json.load(f)
    try:
        return report(ev)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        print(f"NOT VERIFIED: the file is not a complete ColdProof evidence file ({safe(e)})")
        return 1


def held_reasons(f) -> tuple[list[tuple], object]:
    """ColdProof's recorded verdict. Anything unexpected here counts as held (stricter)."""
    if f is None:
        return [], None
    if not isinstance(f, dict) or not isinstance(f.get("held", []), list):
        return [("file", "ColdProof's findings in this file are unreadable")], "unreadable"
    held = [(h.get("check"), h.get("detail")) if isinstance(h, dict) else ("finding", h)
            for h in f.get("held") or []]
    return held, f.get("verdict")


def report(ev: dict) -> int:
    sid = ev["shipment_id"]
    problems, all_records, codes = [], [], {}
    print(f"Shipment {safe(sid)}")
    if not ev.get("devices"):
        problems.append("the file holds no logger, so there is nothing to verify")
    for dev in ev.get("devices") or []:
        p, recs = check_device(sid, dev)
        problems += p
        all_records += recs
        _, fp = key_fingerprint(dev["public_key_pem"])
        print(f"  logger {safe(dev['device_id'])}: {len(recs)} records, "
              f"{'all hashes, signatures and links verified' if not p else f'{len(p)} problem(s)'}")
        print(f"    key fingerprint {fp[:32]}  (compare with the one on your Stripe invoice)")
        for r in recs:
            if r["type"] == "checkpoint":
                codes[(dev["device_id"], r["seq"])] = r["challenge_code"]
    seen = set()
    for sc in ev.get("scans") or []:
        ok = codes.get((sc.get("device_id"), sc["chain_seq"])) == sc["challenge_code"]
        seen.add(sc["kind"])
        print(f"  scan {safe(sc['kind'])}: one-time code {'found in' if ok else 'NOT in'} the "
              f"signed chain of {safe(sc.get('device_id'))} at record {safe(sc['chain_seq'])}"
              f"{' (demo replay)' if sc.get('replay') else ''}")
        if not ok:
            problems.append(f"scan {safe(sc['kind'])}: code not signed into the chain")
    photos = {}
    for sc in ev.get("scans") or []:
        if sc.get("photo_sha256"):
            photos.setdefault(sc["photo_sha256"], []).append(safe(sc["kind"]))
    for kinds in photos.values():
        if len(kinds) > 1:
            problems.append("the same photo is used for the " + " and ".join(kinds) + " scans")
    missing = [k for k in SCANS if k not in seen]
    if missing:
        problems.append("no " + ", ".join(missing) + " scan yet (the trip is not complete)")
    terms = ev.get("terms") or {}
    if terms.get("body") is None:
        problems.append("no frozen terms in the file")
    else:
        ok = sha256_hex(canonical(terms["body"])) == terms.get("canonical_hash")
        print(f"  terms: {'match' if ok else 'DO NOT match'} fingerprint "
              f"{safe(terms.get('canonical_hash') or '')[:16]}")
        if not ok:
            problems.append("terms do not hash to the published fingerprint")
    readings = sorted((r for r in all_records if r["type"] == "reading"), key=lambda r: r["ts"])
    if readings:
        lo = min(r["temp_mC"] for r in readings) / 1000
        hi = max(r["temp_mC"] for r in readings) / 1000
        print(f"  readings: {len(readings)}, lowest {lo:g} °C, highest {hi:g} °C")
        rng = (terms.get("body") or {}).get("range_mC")
        if rng:
            out = sum(b["ts"] - a["ts"] for a, b in zip(readings, readings[1:])
                      if not rng["min"] <= a["temp_mC"] <= rng["max"])
            print(f"  outside the agreed {rng['min'] / 1000:g} to {rng['max'] / 1000:g} °C: "
                  f"about {out // 60} min in total (before the terms' tolerance and leg split)")
    print()
    if problems:
        print("NOT VERIFIED:")
        for p in problems[:50]:
            print("  - " + p)
        return 1
    held, verdict = held_reasons(ev.get("coldproof_findings"))
    if held or verdict not in (None, "pass"):
        print("SIGNED LOG INTACT, BUT NOT CLEARED: ColdProof held this shipment for manual review:")
        for check, detail in held[:20]:
            print(f"  - {safe(check)}: {safe(detail, 300)}")
        print("These checks need data outside this file, so they are reported here, not redone.")
        return 3
    print("VERIFIED: every record is signed by its logger, the chain is unbroken, all four scan")
    print("codes are signed into it and the terms match. Check that the key fingerprint above")
    print("matches the one printed on your Stripe invoice: that ties the log to the logger.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python verify.py records.json")
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
