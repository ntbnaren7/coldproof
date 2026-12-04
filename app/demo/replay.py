"""Labelled demo replay (decision log 2026-12-03): admin-only, DEMO_MODE, demo shipments only.

Plays a scenario (clean, case_a, case_b, case_c, tampered) through the SAME scan pipeline the
phones use, so the evidence is produced and checked exactly as in a live run:

  real one-time code issued to the right party (G1, G13) -> the script logger signs it into its
  chain (G2) -> a phone key held by the replay signs the bundle -> a generated photo whose hash is
  signed (G4) -> a location the admin armed for this scan (G6, simulated) -> submit_scan.

The one difference from a live scan: the server time is the scenario's time, so a 14-hour trip
can be shown in a minute. That is never hidden:
  * checkpoints.replay = true (a DB trigger refuses it on non-demo shipments),
  * G3 keeps the real wall clock next to the scenario time, the audit entry says replay,
  * every page and the invoice footer say "demo replay".
The readings are then uploaded through normal ingest, and the admin runs the final verification
from the page as usual. The invoice that results is a real Stripe (test mode) invoice.
"""

import base64
import hashlib
import io
import os
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from app import audit
from app.canonical import canonical
from app.carrier import feed as carrier_feed
from app.config import settings
from app.ingest import readings as ingest_mod
from app.scans import service
from app.state_machine import SCAN_PARTY
from logger_sim import scenario
from logger_sim.device import Logger

SCENARIOS = ("clean", "case_a", "case_b", "case_c", "tampered", "forged_handover")
SCEN_DIR = Path(scenario.__file__).resolve().parent / "scenarios"
SERVER_LAG_S = 20


class ReplayError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class _Phone:
    """A replay-held phone key (P-256, WebCrypto-style r||s signatures), one per user per run."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        n = self.key.public_key().public_numbers()
        self.jwk = {"kty": "EC", "crv": "P-256", "x": _b64u(n.x), "y": _b64u(n.y)}
        self.id: str | None = None

    def sign(self, data: bytes) -> str:
        r, s = decode_dss_signature(self.key.sign(data, ec.ECDSA(hashes.SHA256())))
        return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


def _b64u(i: int) -> str:
    return base64.urlsafe_b64encode(i.to_bytes(32, "big")).rstrip(b"=").decode()


def photo_jpeg(label: str) -> bytes:
    """A unique stand-in camera photo: a random 8x8 block pattern (so its perceptual hash is
    unlike any other photo's, G5) with the replay label in the JPEG comment."""
    from PIL import Image
    im = Image.frombytes("L", (8, 8), os.urandom(64)).resize((640, 480), Image.Resampling.NEAREST)
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=85,
                           comment=f"ColdProof demo replay: {label}".encode())
    return out.getvalue()


def reworked_copy(data: bytes) -> bytes:
    """The 'old photo' attack: an earlier photo, brightened a little and re-saved at a different
    quality, so its bytes (and SHA-256) differ but it still looks the same (G5 near copy)."""
    from PIL import Image, ImageEnhance
    with Image.open(io.BytesIO(data)) as im:
        im2 = ImageEnhance.Brightness(im.convert("RGB")).enhance(1.06)
        out = io.BytesIO()
        im2.save(out, "JPEG", quality=72)
    return out.getvalue()


def demo_awb(sid: str) -> str:
    """A valid, per-shipment Emirates (176) air waybill: 7-digit serial + mod-7 check digit."""
    serial = int(hashlib.sha256(sid.encode()).hexdigest(), 16) % 10_000_000
    return f"176-{serial:07d}{serial % 7}"


def _users(conn, s: dict) -> dict[str, dict]:
    out = {}
    for party, org in (("exporter", s["exporter_id"]), ("importer", s["importer_id"]),
                       ("forwarder", s["forwarder_id"])):
        u = conn.execute("SELECT id, email, party, org_id FROM users WHERE party = %s AND"
                         " org_id = %s ORDER BY id LIMIT 1", (party, org)).fetchone()
        if u is None:
            raise ReplayError(409, f"no {party} user for this shipment")
        out[party] = u
    return out


def _logger(conn, admin: dict, sid: str) -> Logger:
    """A fresh script logger for this shipment, registered and paired like any logger."""
    dev = f"lgr-{sid}"[:64]
    lg = Logger(dev)
    lg.init()
    actor = f"user:{admin['id']}"
    ingest_mod.register_device(conn, dev, lg.public_key(), actor=actor)
    paired = conn.execute("SELECT device_id FROM shipment_devices WHERE shipment_id = %s",
                          (sid,)).fetchall()
    if paired and {p["device_id"] for p in paired} != {dev}:
        raise ReplayError(409, "another logger is already paired to this shipment")
    if not paired:
        ingest_mod.pair_device(conn, sid, dev, "core", actor=actor)
    conn.commit()
    return lg


def replay(conn, admin: dict, sid: str, name: str, *, now: int | None = None) -> dict:
    if admin.get("party") != "admin":
        raise ReplayError(403, "only an admin can run a demo replay")
    if not settings.demo_mode:
        raise ReplayError(403, "demo replay is off (DEMO_MODE=false)")
    if name not in SCENARIOS:
        raise ReplayError(422, f"scenario must be one of {', '.join(SCENARIOS)}")
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None:
        raise ReplayError(404, "shipment not found")
    if not s["is_demo"]:
        raise ReplayError(403, "replay only on demo shipments")
    if s["state"] != "DEPOSIT_PAID":
        raise ReplayError(409, f"replay starts at dispatch: the deposit must be paid and no scan "
                          f"made yet (state {s['state']})")
    if conn.execute("SELECT 1 FROM readings WHERE shipment_id = %s LIMIT 1", (sid,)).fetchone():
        raise ReplayError(409, "this shipment already has logger readings")
    users = _users(conn, s)
    lg = _logger(conn, admin, sid)

    sc = scenario.load(SCEN_DIR / f"{name}.yaml")
    sc["shipment_id"], sc["device_id"] = sid, lg.device_id
    sc = scenario.end_at(sc, (now or int(time.time())) - 180)
    tl = scenario.build(sc)
    lg.start(sid, force=True)
    events = sorted([(t, 0, "reading", v) for t, v in tl.readings] +
                    [(t, 1, "checkpoint", k) for t, k in tl.checkpoints])
    phones: dict[str, _Phone] = {}
    scans = []
    photos: dict[str, bytes] = {}
    awb = s["awb_number"] or demo_awb(sid)
    # The airline's own record of the real trip (mock feed), aligned to the scenario's dispatch.
    # A scenario that forges a scan time changes the scan, never this feed.
    true_dispatch = scenario.ts_of(sc["checkpoints"]["dispatch"])
    reuse = (sc.get("replay") or {}).get("reuse_photo", {})
    for t, _, typ, val in events:
        if typ == "reading":
            lg.read(sid, val, t)
            continue
        kind = val
        user = users[SCAN_PARTY[kind]]
        phone = phones.get(user["id"])
        if phone is None:
            phone = _Phone()
            phone.id = service.register_scanner(conn, user, phone.jwk)["id"]
            conn.commit()
            phones[user["id"]] = phone
        try:
            service.arm_simulation(conn, admin, sid, kind, awb)
            conn.commit()
            code = service.issue_challenge(conn, user, sid, kind)["code"]
            conn.commit()
        except service.ScanRejected as e:
            conn.rollback()
            raise ReplayError(e.status, f"{kind}: {e.message}") from e
        env = lg.sign_challenge(sid, code, t)
        src = reuse.get(kind)
        photo = reworked_copy(photos[src]) if src in photos else photo_jpeg(f"{sid} {kind} {name}")
        photos[kind] = photo
        bundle = {"shipment_id": sid, "kind": kind, "code": code,
                  "photo_sha256": hashlib.sha256(photo).hexdigest(),
                  "scanner_device_id": phone.id,
                  "location": {"source": "simulated", "fixes": []}, "logger": env,
                  "awb_number": awb if kind == "handover" else None, "seal_number": None}
        try:
            r = service.submit_scan(conn, user, canonical(bundle).decode(),
                                    phone.sign(canonical(bundle)), photo,
                                    replay_ts=t + SERVER_LAG_S)
        except service.ScanRejected as e:
            conn.commit()                       # keep the scan.rejected audit entry
            raise ReplayError(e.status, f"{kind} scan refused: {e.message}") from e
        if kind == "dispatch":
            # Written only once the trip has really started, so a refused first attempt leaves
            # no stale airline data behind for a retry.
            carrier_feed.insert_mock_feed(conn, awb, true_dispatch, source="mock_feed:demo")
        conn.commit()
        scans.append({"kind": kind, "checkpoint_id": r["checkpoint_id"],
                      "geofence": r["geofence"]["result"], "integrity": r["integrity"]["result"]})

    envs = lg.envelopes(sid)
    for edit in sc.get("tamper", []) or []:     # scenario: edited AFTER signing, without the key
        at = scenario.ts_of(edit["at"])
        hit = [e for e in envs if e["record"]["ts"] == at and e["record"]["type"] == "reading"]
        if hit:
            hit[0]["record"]["temp_mC"] = edit["temp_mC"]
    stored = rejected = 0
    for i in range(0, len(envs), ingest_mod.MAX_BATCH):
        try:
            got = ingest_mod.ingest(conn, sid, lg.device_id, envs[i:i + ingest_mod.MAX_BATCH],
                                    actor=f"user:{admin['id']}")
            stored += got.stored
            conn.commit()
        except ingest_mod.IngestError:
            conn.commit()                      # the rejection is recorded; evidence stays short
            rejected += len(envs[i:i + ingest_mod.MAX_BATCH])
    with conn.transaction():
        audit.append(conn, f"user:{admin['id']}", "demo.replayed",
                     {"scenario": name, "logger": lg.device_id, "records": len(envs),
                      "stored": stored, "rejected_in_batches": rejected,
                      "scans": [x["checkpoint_id"] for x in scans]}, shipment_id=sid)
    conn.commit()
    return {"scenario": name, "scans": scans, "records": len(envs), "stored": stored,
            "rejected": rejected}


def new_demo_shipment(conn, sid: str, *, actor: str) -> dict:
    """A fresh $8,000 demo shipment on the demo lane with the demo parties (CLI only)."""
    from app.models.shipments import create_shipment
    tpl = conn.execute("SELECT * FROM shipments WHERE id = 'shp_demo'").fetchone()
    if tpl is None:
        raise ReplayError(409, "seed the database first")
    row = create_shipment(conn, exporter_id=tpl["exporter_id"], importer_id=tpl["importer_id"],
                          goods_value_minor=800_000, currency="usd", actor=actor,
                          lane_id=tpl["lane_id"], shipment_id=sid, is_demo=True)
    conn.execute("UPDATE shipments SET forwarder_id = %s WHERE id = %s",
                 (tpl["forwarder_id"], sid))
    conn.commit()
    return row


if __name__ == "__main__":       # uv run python -m app.demo.replay new shp_case_a
    import sys

    from dotenv import load_dotenv
    load_dotenv()
    from app import db
    with db.connect() as c:
        admin = c.execute("SELECT * FROM users WHERE party = 'admin' ORDER BY id"
                          " LIMIT 1").fetchone()
        if sys.argv[1:2] == ["new"]:
            print(new_demo_shipment(c, sys.argv[2], actor=f"user:{admin['id']}")["id"])
        elif sys.argv[1:2] == ["run"]:
            print(replay(c, admin, sys.argv[2], sys.argv[3]))
        else:
            print("usage: python -m app.demo.replay new <shipment_id> | run <shipment_id> "
                  f"<{'|'.join(SCENARIOS)}>")
