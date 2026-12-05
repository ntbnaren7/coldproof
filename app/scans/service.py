"""Live scans (HANDOFF 9.2 G1-G6, G11, G13; 9.3).

A scan counts only if ALL of these hold (rule 27-29):
  G13  signed-in user of the right party and organisation, on a registered, active phone key
  G1   a one-time server code for (shipment, kind, user), at most 120 s old, never used before
  G2   the paired logger signed that exact code into its own chain (checkpoint record)
  G3   scan time = server receipt time; phone clocks and photo metadata are ignored
  G4   the photo bytes hash to what the phone signed in the bundle (in-app camera only)
  G6   location: verified place geofence + location integrity S1-S7 (flag -> manual review)
  G11  chain head + photo hash e-mailed to both parties at once
G5 (exact photo reuse) is recorded here; perceptual reuse is step 9. Any flag or fail is
recorded in guardrail_results and goes to manual review at verification (G14), never a payout.
"""

import hashlib
import os
import secrets
import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app import audit, awb, chain, crypto, demo_location, location_integrity, reference
from app.canonical import CanonicalError, canonical, sha256_hex
from app.config import settings
from app.ids import new_id
from app.ingest import readings as ingest_mod
from app.scans import phone_keys, photo_hash
from app.state_machine import SCAN_PARTY, TransitionError, shipment_machine

CHALLENGE_TTL_S = 120
GRANT_TTL_S = 15 * 60
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"        # no 0/O, 1/I
MAX_PHOTO_BYTES = 6 * 1024 * 1024
KINDS = ("dispatch", "handover", "collection", "delivery")
BUNDLE_KEYS = {"shipment_id", "kind", "code", "photo_sha256", "scanner_device_id", "location",
               "logger", "awb_number", "seal_number"}
SCAN_FROM_STATE = {"dispatch": "DEPOSIT_PAID", "handover": "IN_EXPORTER_LEG",
                   "collection": "IN_CARRIER_LEG", "delivery": "IN_IMPORTER_LEG"}
# Road-travel physics (S7) only between ground scans in the same country.
PREV_GROUND = {"handover": "dispatch", "delivery": "collection"}


class ScanRejected(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def photo_dir() -> Path:
    return Path(os.environ.get("PHOTO_DIR", Path(__file__).resolve().parents[2] / "data" /
                               "photos"))


# --- G13: who may scan what ------------------------------------------------------------------

def check_party(user: dict, shipment: dict, kind: str) -> None:
    need = SCAN_PARTY[kind]
    if user["party"] != need:
        raise ScanRejected(403, "wrong_party", f"a {kind} scan must be made by the {need}")
    org = {"exporter": shipment["exporter_id"], "importer": shipment["importer_id"],
           "forwarder": shipment.get("forwarder_id")}[need]
    if org is None:
        raise ScanRejected(409, "no_forwarder", "no forwarder is assigned to this shipment")
    if user["org_id"] != org:
        raise ScanRejected(403, "wrong_party", f"you are not this shipment's {need}")


def allowed_kinds(user: dict, shipment: dict) -> list[str]:
    out = []
    for kind in KINDS:
        if shipment["state"] != SCAN_FROM_STATE[kind]:
            continue
        try:
            check_party(user, shipment, kind)
            out.append(kind)
        except ScanRejected:
            pass
    return out


def _shipment(conn, sid: str) -> dict:
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None:
        raise ScanRejected(404, "not_found", "shipment not found")
    return s


# --- phone keys ------------------------------------------------------------------------------

def register_scanner(conn, user: dict, jwk: Any) -> dict:
    try:
        phone_keys.load_jwk(jwk)
    except phone_keys.BadKey as e:
        raise ScanRejected(422, "bad_key", str(e)) from e
    pub = phone_keys.public_jwk(jwk)
    tp = phone_keys.thumbprint(pub)
    with conn.transaction():
        row = conn.execute("SELECT * FROM scanner_devices WHERE jwk_thumbprint = %s",
                           (tp,)).fetchone()
        if row:
            if row["user_id"] != user["id"]:
                raise ScanRejected(409, "key_in_use", "this phone key belongs to another user")
            return row
        row = conn.execute(
            "INSERT INTO scanner_devices (id, user_id, party, public_key_jwk, jwk_thumbprint)"
            " VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (new_id("scn"), user["id"], user["party"], Jsonb(pub), tp)).fetchone()
        audit.append(conn, f"user:{user['id']}", "scanner.registered",
                     {"scanner_device_id": row["id"], "thumbprint": tp})
    return row


# --- G1: one-time codes ----------------------------------------------------------------------

def issue_challenge(conn, user: dict, sid: str, kind: str) -> dict:
    if kind not in KINDS:
        raise ScanRejected(422, "bad_kind", f"kind must be one of {KINDS}")
    s = _shipment(conn, sid)
    check_party(user, s, kind)
    if s["state"] != SCAN_FROM_STATE[kind]:
        raise ScanRejected(409, "wrong_state", f"a {kind} scan is not due (state {s['state']})")
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO scan_challenges (code, shipment_id, kind, issued_to_user, expires_at)"
            " VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s)) RETURNING *",
            (code, sid, kind, user["id"], CHALLENGE_TTL_S)).fetchone()
        audit.append(conn, f"user:{user['id']}", "scan.challenge_issued",
                     {"kind": kind, "code_sha256": sha256_hex(code.encode()),
                      "expires_at": row["expires_at"].isoformat()}, shipment_id=sid)
    return {"code": code, "expires_at": row["expires_at"].isoformat(),
            "ttl_s": CHALLENGE_TTL_S}


# --- demo: the logger signs the code (stands in for the physical logger's button/NFC) -------

def logger_sim_sign(conn, user: dict, sid: str, code: str) -> dict:
    """DEMO_MODE only. Signs the code into the paired logger's local chain on this machine,
    exactly as `logger.py sign-challenge` would. A real logger does this itself."""
    if not settings.demo_mode:
        raise ScanRejected(403, "demo_only", "the logger simulator is off (DEMO_MODE=false)")
    ch = conn.execute("SELECT * FROM scan_challenges WHERE code = %s AND shipment_id = %s",
                      (code, sid)).fetchone()
    if ch is None or ch["issued_to_user"] != user["id"] or ch["used_at"] is not None:
        raise ScanRejected(409, "bad_code", "that code was not issued to you or is used")
    dev = conn.execute("SELECT device_id FROM shipment_devices WHERE shipment_id = %s"
                       " ORDER BY position LIMIT 1", (sid,)).fetchone()
    if dev is None:
        raise ScanRejected(409, "no_logger", "no logger paired to this shipment: the exporter "
                           "starts it from the shipment page (Start the demo logger)")
    from logger_sim.device import Logger, LoggerError
    lg = Logger(dev["device_id"])
    try:
        now = int(time.time())
        if dev["device_id"].startswith("lgr-live-"):          # the live demo logger keeps logging
            _demo_record_and_upload(conn, lg, sid, now)
            conn.commit()
        env = lg.sign_challenge(sid, code, now)
    except LoggerError as e:
        raise ScanRejected(409, "logger_error", f"logger: {e}") from e
    except ingest_mod.IngestError as e:
        conn.rollback()
        raise ScanRejected(e.status, "logger_upload", e.message) from e
    return env


DEMO_START_MC = 2600        # the simulator's first reading, in range (same baseline as the replays)
DEMO_INTERVAL_S = 300       # a reading every 5 minutes, as the logger is configured


def _demo_temp(ts: int) -> int:
    """A gentle in-range wander (2.48 to 2.72 C), so the trace is never flat."""
    return DEMO_START_MC + ((ts // DEMO_INTERVAL_S) * 37) % 240 - 120


def _demo_record_and_upload(conn, lg, sid: str, now: int) -> None:
    """The live logger keeps recording: readings every 5 minutes since its last record, then
    its whole chain so far is uploaded (exact duplicates are ignored by ingest)."""
    envs = lg.envelopes(sid)
    last = envs[-1]["record"]["ts"] if envs else None
    if last is None:
        lg.read(sid, _demo_temp(now), now)
    else:
        t = last + DEMO_INTERVAL_S
        while t <= now:
            lg.read(sid, _demo_temp(t), t)
            t += DEMO_INTERVAL_S
        if lg.envelopes(sid)[-1]["record"]["ts"] < now:     # and one at the scan itself
            lg.read(sid, _demo_temp(now), now)
    ingest_mod.ingest(conn, sid, lg.device_id, lg.envelopes(sid))


def start_demo_logger(conn, user: dict, sid: str) -> dict:
    """DEMO_MODE only, demo shipments only. Gets the script logger ready for LIVE phone scans,
    as switching on a physical logger would: its own key, registered, paired as `core`, its
    chain started for this shipment and a first reading. Only the shipment's exporter or an
    admin may do it (the same rule as pairing). Replays use their own logger, so a shipment
    started here cannot also be replayed (the replay refuses: another logger is paired)."""
    if not settings.demo_mode:
        raise ScanRejected(403, "demo_only", "the logger simulator is off (DEMO_MODE=false)")
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    if s is None:
        raise ScanRejected(404, "not_found", "shipment not found")
    if not s["is_demo"]:
        raise ScanRejected(403, "demo_only", "the logger simulator is for demo shipments only")
    if user["party"] != "admin" and not (user["party"] == "exporter"
                                         and user["org_id"] == s["exporter_id"]):
        raise ScanRejected(403, "not_allowed", "only the shipment's exporter can start its logger")
    if conn.execute("SELECT 1 FROM checkpoints WHERE shipment_id = %s LIMIT 1", (sid,)).fetchone():
        raise ScanRejected(409, "already_scanned", "this shipment already has scans")
    dev = f"lgr-live-{sid}"[:64]
    paired = {r["device_id"] for r in conn.execute(
        "SELECT device_id FROM shipment_devices WHERE shipment_id = %s", (sid,))}
    if paired and paired != {dev}:
        raise ScanRejected(409, "other_logger", "another logger is already paired to this shipment")
    from logger_sim.device import Logger, LoggerError
    lg = Logger(dev)
    actor = f"user:{user['id']}"
    try:
        try:
            pub = lg.public_key()
        except LoggerError:
            lg.init()
            pub = lg.public_key()
        ingest_mod.register_device(conn, dev, pub, actor=actor)
        if not paired:
            ingest_mod.pair_device(conn, sid, dev, "core", actor=actor)
        if not lg.chain_path(sid).exists():
            lg.start(sid)
        _demo_record_and_upload(conn, lg, sid, int(time.time()))
    except LoggerError as e:
        conn.rollback()
        raise ScanRejected(409, "logger_error", f"logger: {e}") from e
    except ingest_mod.IngestError as e:
        conn.rollback()
        raise ScanRejected(e.status, "logger_pairing", e.message) from e
    audit.append(conn, actor, "logger.demo_started",
                 {"device_id": dev, "simulated": True}, shipment_id=sid)
    conn.commit()
    return {"device_id": dev}


# --- demo: admin arms one simulated location -------------------------------------------------

def arm_simulation(conn, admin: dict, sid: str, kind: str, awb_number: str | None = None) -> dict:
    """`awb_number` only picks the airline's terminal for a handover not yet scanned; the scan
    itself still carries (and is checked against) its own AWB."""
    if admin["party"] != "admin":
        raise ScanRejected(403, "admin_only", "only an admin can arm a simulated location")
    if not settings.demo_mode:
        raise ScanRejected(403, "demo_only", "simulation is off (DEMO_MODE=false)")
    s = _shipment(conn, sid)
    if not s["is_demo"]:
        raise ScanRejected(403, "not_demo", "simulation only on demo shipments")
    places = reference.expected_places(conn, s, kind, s["awb_number"] or awb_number)
    if not places:
        raise ScanRejected(409, "no_place", f"no verified place for the {kind} scan to simulate")
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO simulation_grants (id, shipment_id, kind, place_id, granted_by,"
            " expires_at) VALUES (%s, %s, %s, %s, %s, now() + make_interval(secs => %s))"
            " RETURNING *", (new_id("sim"), sid, kind, places[0]["id"], admin["id"],
                             GRANT_TTL_S)).fetchone()
        audit.append(conn, f"user:{admin['id']}", "scan.simulation_armed",
                     {"kind": kind, "place_id": places[0]["id"], "grant_id": row["id"]},
                     shipment_id=sid)
    return row


def open_grant(conn, sid: str, kind: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM simulation_grants WHERE shipment_id = %s AND kind = %s AND used_at IS NULL"
        " AND expires_at > now() ORDER BY granted_at DESC LIMIT 1", (sid, kind)).fetchone()


# --- the scan --------------------------------------------------------------------------------

def _reject(conn, user: dict, sid: str | None, e: ScanRejected) -> ScanRejected:
    """Every refused scan is in the ledger (who, what, why); nothing else is stored."""
    try:
        conn.rollback()
        if sid and conn.execute("SELECT 1 FROM shipments WHERE id = %s", (sid,)).fetchone():
            audit.append(conn, f"user:{user['id']}", "scan.rejected",
                         {"code": e.code, "reason": e.message[:300]}, shipment_id=sid)
            conn.commit()
    except psycopg.Error:
        conn.rollback()
    return e


def submit_scan(conn, user: dict, bundle_text: str, bundle_sig: str, photo: bytes,
                network_country: str | None = None, *, replay_ts: int | None = None) -> dict:
    """`replay_ts` is for the labelled demo replay only (app/demo/replay.py; never reachable
    from HTTP): the scan is stored with the scenario's server time and labelled replay."""
    try:
        return _submit(conn, user, bundle_text, bundle_sig, photo, network_country, replay_ts)
    except ScanRejected as e:
        sid = None
        try:
            import json
            sid = json.loads(bundle_text).get("shipment_id")
        except (ValueError, AttributeError):
            pass
        raise _reject(conn, user, sid if chain.valid_id(sid) else None, e) from None


def _parse_bundle(bundle_text: str) -> dict:
    import json
    if len(bundle_text) > 64_000:
        raise ScanRejected(413, "too_large", "bundle too large")
    try:
        b = json.loads(bundle_text)
        canonical(b)                                    # integers only, valid UTF-8
    except (ValueError, CanonicalError) as e:
        raise ScanRejected(422, "bad_bundle", f"bundle is not canonical-safe JSON: {e}") from e
    if not isinstance(b, dict) or set(b) != BUNDLE_KEYS:
        raise ScanRejected(422, "bad_bundle", f"bundle must have exactly {sorted(BUNDLE_KEYS)}")
    if not chain.valid_id(b["shipment_id"]) or b["kind"] not in KINDS:
        raise ScanRejected(422, "bad_bundle", "bad shipment_id or kind")
    if not (isinstance(b["code"], str) and len(b["code"]) == 6):
        raise ScanRejected(422, "bad_bundle", "bad code")
    if not (isinstance(b["photo_sha256"], str) and chain.HASH_RE.fullmatch(b["photo_sha256"])):
        raise ScanRejected(422, "bad_bundle", "photo_sha256 must be 64 hex characters")
    loc = b["location"]
    if not isinstance(loc, dict) or set(loc) != {"source", "fixes"} or \
            loc["source"] not in ("device_gps", "simulated") or not isinstance(loc["fixes"], list) \
            or len(loc["fixes"]) > 60:
        raise ScanRejected(422, "bad_bundle", "location must be {source, fixes[<=60]}")
    for f in loc["fixes"]:
        if not isinstance(f, dict) or set(f) != {"lat_e7", "lng_e7", "accuracy_m", "t_ms"} or \
                not all(isinstance(f[k], int) and not isinstance(f[k], bool) for k in f) or \
                not (-900_000_000 <= f["lat_e7"] <= 900_000_000) or \
                not (-1_800_000_000 <= f["lng_e7"] <= 1_800_000_000) or \
                not 0 <= f["accuracy_m"] <= 100_000:
            raise ScanRejected(422, "bad_bundle", "each fix is {lat_e7, lng_e7, accuracy_m, t_ms}"
                               " integers")
    for k in ("awb_number", "seal_number"):
        if b[k] is not None and not (isinstance(b[k], str) and len(b[k]) <= 40):
            raise ScanRejected(422, "bad_bundle", f"{k} must be a short string or null")
    return b


def _submit(conn, user, bundle_text, bundle_sig, photo, network_country, replay_ts=None):
    wall_ms = int(time.time() * 1000)
    received_ms = wall_ms                            # G3: the only clock that counts
    b = _parse_bundle(bundle_text)
    sid, kind, code = b["shipment_id"], b["kind"], b["code"]
    s = _shipment(conn, sid)
    if replay_ts is not None:
        if not (settings.demo_mode and s["is_demo"]):
            raise ScanRejected(403, "demo_only", "replay is for demo shipments in DEMO_MODE")
        if b["location"]["source"] != "simulated" or replay_ts * 1000 > wall_ms:
            raise ScanRejected(422, "bad_replay", "a replay uses a simulated location and a "
                               "past scenario time")
        received_ms = replay_ts * 1000

    # G13 party + phone key, and the signature over the exact bundle.
    check_party(user, s, kind)
    dev = conn.execute("SELECT * FROM scanner_devices WHERE id = %s",
                       (b["scanner_device_id"],)).fetchone()
    if dev is None or dev["user_id"] != user["id"] or dev["status"] != "active":
        raise ScanRejected(403, "bad_phone", "phone key not registered to you (or revoked)")
    key = phone_keys.load_jwk(dev["public_key_jwk"])
    if not phone_keys.verify_p1363(key, canonical(b), bundle_sig):
        raise ScanRejected(403, "bad_bundle_sig", "bundle signature does not verify with your "
                           "phone key")

    # G4 photo: bytes match the signed hash; a real image; not seen before (G5 exact).
    if not photo or len(photo) > MAX_PHOTO_BYTES:
        raise ScanRejected(422, "bad_photo", "photo missing or too large")
    if not (photo[:3] == b"\xff\xd8\xff" or photo[:8] == b"\x89PNG\r\n\x1a\n"):
        raise ScanRejected(422, "bad_photo", "photo must be a JPEG or PNG from the camera")
    photo_sha = hashlib.sha256(photo).hexdigest()
    if photo_sha != b["photo_sha256"]:
        raise ScanRejected(422, "photo_mismatch", "photo is not the one the phone signed")
    reused = conn.execute("SELECT checkpoint_id FROM photos WHERE sha256 = %s LIMIT 1",
                          (photo_sha,)).fetchone()
    try:
        phash = photo_hash.dhash(photo)
        shapes = photo_hash.variants(photo)          # mirrored / rotated copies count too
    except photo_hash.BadImage as e:
        raise ScanRejected(422, "bad_photo", str(e)) from e
    # Near-duplicate of ANY earlier photo (this scale: a scan of all hashes; production would
    # use a BK-tree or an index on hash bands).
    near = None
    rows = [] if photo_hash.low_detail(phash) else conn.execute(
        "SELECT checkpoint_id, phash FROM photos WHERE phash IS NOT NULL").fetchall()
    for p in rows:
        if photo_hash.low_detail(p["phash"]):
            continue
        d = min(photo_hash.distance(v, p["phash"]) for v in shapes)
        if d <= photo_hash.NEAR_BITS and (near is None or d < near[1]):
            near = (p["checkpoint_id"], d)

    # G2 logger: the paired logger signed THIS code into its chain.
    env = b["logger"]
    paired = conn.execute(
        "SELECT d.* FROM shipment_devices sd JOIN devices d ON d.id = sd.device_id"
        " WHERE sd.shipment_id = %s", (sid,)).fetchall()
    rec = env.get("record") if isinstance(env, dict) else None
    dev_row = next((d for d in paired if isinstance(rec, dict) and
                    rec.get("device_id") == d["id"]), None)
    if dev_row is None or dev_row["status"] != "active":
        raise ScanRejected(422, "logger_unpaired", "the logger record is not from an active "
                           "logger paired to this shipment")
    problem = ingest_mod.check_envelope(env, crypto.load_public(dev_row["public_key_pem"]),
                                        sid, dev_row["id"])
    if problem:
        raise ScanRejected(422, "logger_bad", f"logger record refused: {problem}")
    if rec["type"] != "checkpoint" or rec["challenge_code"] != code:
        raise ScanRejected(422, "logger_code", "the logger did not sign this scan's code")

    # Handover carries the AWB (IATA mod-7) that ties the carrier leg to the airline (G7).
    awb_number = None
    if kind == "handover" or b["awb_number"]:
        try:
            awb_number = awb.normalise(b["awb_number"] or "")
        except awb.InvalidAWB as e:
            raise ScanRejected(422, "bad_awb", f"AWB: {e}") from e
        airline = conn.execute("SELECT * FROM airlines WHERE awb_prefix = %s",
                               (awb.prefix_of(awb_number),)).fetchone()
        if airline is None:
            # A typo in the prefix still passes the mod-7 check (it covers the serial only).
            # Unknown airline = no terminal to geofence and no airline record to compare (G7).
            raise ScanRejected(422, "unknown_airline", f"AWB prefix {awb.prefix_of(awb_number)} "
                               "is not a known airline; check the air waybill")
        if s["awb_number"] and s["awb_number"] != awb_number:
            raise ScanRejected(409, "awb_mismatch", "AWB differs from the one on file")
        # One air waybill = one consignment: borrowing another shipment's AWB would borrow its
        # airline records (G7/G8).
        other = conn.execute("SELECT id FROM shipments WHERE awb_number = %s AND id <> %s"
                             " AND state <> 'CANCELLED' LIMIT 1", (awb_number, sid)).fetchone()
        if other:
            raise ScanRejected(409, "awb_in_use", "this AWB belongs to another shipment")

    # G6 location: simulated only via an admin-armed grant on a demo shipment (S1).
    grant = None
    fixes = b["location"]["fixes"]
    if b["location"]["source"] == "simulated":
        grant = open_grant(conn, sid, kind)
        if grant is None and user["party"] != "admin":
            raise ScanRejected(403, "simulation_refused", "simulated location needs an admin "
                               "to arm it for this scan (demo shipments only)")
        place = conn.execute("SELECT * FROM places WHERE id = %s",
                             (grant["place_id"],)).fetchone() if grant else None
        if place is None:
            raise ScanRejected(409, "simulation_refused", "no place armed for simulation")
        fixes = demo_location.trace(place, received_ms - 1500, seed=received_ms % 997)
    best = min(fixes, key=lambda f: f["accuracy_m"]) if fixes else None
    prev = None
    if kind in PREV_GROUND:
        p = conn.execute("SELECT gps_lat_e7, gps_lng_e7, server_received_at, kind FROM checkpoints"
                         " WHERE shipment_id = %s AND kind = %s",
                         (sid, PREV_GROUND[kind])).fetchone()
        if p and p["gps_lat_e7"] is not None:
            prev = {"lat_e7": p["gps_lat_e7"], "lng_e7": p["gps_lng_e7"], "kind": p["kind"],
                    "received_s": int(p["server_received_at"].timestamp())}
    gf = reference.geofence_scan(conn, s, kind, best and best["lat_e7"], best and best["lng_e7"],
                                 best and best["accuracy_m"], awb_number or s["awb_number"])
    expected_country = None
    if gf.place_id:
        pl = conn.execute("SELECT p.*, a.country AS ac FROM places p LEFT JOIN airports a"
                          " ON a.iata = p.airport_iata WHERE p.id = %s", (gf.place_id,)).fetchone()
        expected_country = pl["ac"] if pl else None
    try:
        integ = location_integrity.assess(
            source=b["location"]["source"], fixes=fixes, server_received_ms=received_ms,
            demo_mode=settings.demo_mode, shipment_is_demo=s["is_demo"],
            actor_party=user["party"], admin_grant=grant is not None,
            network_country=network_country, expected_country=expected_country,
            prev_ground_scan=prev)
    except location_integrity.SimulationNotAllowed as e:
        raise ScanRejected(403, "simulation_refused", str(e)) from e

    # Everything checked. One transaction: consume the code (G1), store, transition.
    cid = new_id("chk")
    with conn.transaction():
        ch = conn.execute(
            "UPDATE scan_challenges SET used_at = now(), used_by_checkpoint = %s"
            " WHERE code = %s AND shipment_id = %s AND kind = %s AND issued_to_user = %s"
            " AND used_at IS NULL AND expires_at > now() RETURNING *",
            (cid, code, sid, kind, user["id"])).fetchone()
        if ch is None:
            old = conn.execute("SELECT * FROM scan_challenges WHERE code = %s",
                               (code,)).fetchone()
            if old is None or old["shipment_id"] != sid or old["kind"] != kind or \
                    old["issued_to_user"] != user["id"]:
                raise ScanRejected(403, "code_not_yours", "that code was not issued for this "
                                   "scan to you")
            if old["used_at"] is not None:
                raise ScanRejected(409, "code_used", "that code was already used")
            raise ScanRejected(410, "code_expired", f"that code expired (codes live "
                               f"{CHALLENGE_TTL_S} s)")
        if grant:
            conn.execute("UPDATE simulation_grants SET used_at = now() WHERE id = %s AND"
                         " used_at IS NULL", (grant["id"],))
        try:
            got = ingest_mod.ingest(conn, sid, dev_row["id"], [env], actor=f"user:{user['id']}")
        except ingest_mod.IngestError as e:
            raise ScanRejected(e.status, "logger_ingest", e.message) from e
        if got.conflicts or (got.stored + got.duplicates) != 1:
            # A forked record at an existing seq: the head is not in the evidence chain.
            raise ScanRejected(409, "logger_conflict", "the logger record conflicts with the "
                               "chain already stored (forked log)")
        if awb_number and not s["awb_number"]:
            conn.execute("UPDATE shipments SET awb_number = %s WHERE id = %s", (awb_number, sid))
        conn.execute(
            "INSERT INTO checkpoints (id, shipment_id, kind, device_id, chain_seq, chain_head,"
            " logger_ts, challenge_code, scanner_device_id, user_id, gps_lat_e7, gps_lng_e7,"
            " gps_accuracy_m, network_country, awb_number, seal_number, bundle_json, bundle_sig,"
            " location_source, gps_trace_json, integrity_json, geofence_json, photo_sha256,"
            " bundle_sha256, simulation_grant_id, server_received_at, replay)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
            " %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s / 1000.0), %s)",
            (cid, sid, kind, dev_row["id"], rec["seq"], env["hash"], rec["ts"], code, dev["id"],
             user["id"], best and best["lat_e7"], best and best["lng_e7"],
             best and best["accuracy_m"], (network_country or None),
             awb_number or s["awb_number"], b["seal_number"], Jsonb(b), bundle_sig,
             b["location"]["source"], Jsonb(fixes), Jsonb(integ.as_dict()),
             Jsonb(gf.as_dict()), photo_sha, sha256_hex(canonical(b)),
             grant["id"] if grant else None, received_ms, replay_ts is not None))
        ctype = "image/jpeg" if photo[:3] == b"\xff\xd8\xff" else "image/png"
        conn.execute("INSERT INTO photos (id, checkpoint_id, sha256, storage_path, content_type,"
                     " bytes, phash) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                     (new_id("pho"), cid, photo_sha, f"{photo_sha}.{ctype[6:]}", ctype,
                      len(photo), phash))
        results = {
            "G1": ("pass", {"code_age_ms": wall_ms - int(ch["issued_at"].timestamp() * 1000)}),
            "G2": ("pass", {"logger": dev_row["id"], "seq": rec["seq"], "head": env["hash"]}),
            "G3": ("pass", {"server_received_ms": received_ms, **(
                {"replay": True, "wall_clock_ms": wall_ms} if replay_ts is not None else {})}),
            "G4": ("pass", {"photo_sha256": photo_sha}),
            "G5": (("flag" if reused or near else "pass"),
                   {"phash": phash,
                    **({"exact_reuse_of": reused["checkpoint_id"]} if reused else {}),
                    **({"near_copy_of": near[0], "distance_bits": near[1]} if near else {})}),
            "G6": (_worse(gf.result, integ.result),
                   {"geofence": gf.result, "integrity": integ.result,
                    "simulated": integ.simulated}),
            "G13": ("pass", {"user": user["id"], "party": user["party"], "phone": dev["id"]}),
        }
        for g, (res, detail) in results.items():
            conn.execute("INSERT INTO guardrail_results (shipment_id, guardrail, result,"
                         " detail_json) VALUES (%s, %s, %s, %s)",
                         (sid, g, res, Jsonb({"checkpoint_id": cid, "kind": kind, **detail})))
        audit.append(conn, f"user:{user['id']}", "scan.recorded", {
            "checkpoint_id": cid, "kind": kind, "chain_seq": rec["seq"], "chain_head": env["hash"],
            "photo_sha256": photo_sha, "bundle_sha256": sha256_hex(canonical(b)),
            "location_source": b["location"]["source"], "geofence": gf.result,
            "integrity": integ.result, **({"replay": True, "scenario_ms": received_ms}
                                          if replay_ts is not None else {})}, shipment_id=sid)
        try:
            shipment_machine.fire(conn, sid, f"{kind}_scan", f"user:{user['id']}",
                                  {"checkpoint_id": cid})
        except TransitionError as e:
            raise ScanRejected(409, "transition_refused", str(e)) from e
        _notify_heads(conn, s, kind, cid, rec, env, photo_sha, gf.result, integ.result,
                      b["location"]["source"] + (" (DEMO REPLAY)" if replay_ts else ""))
    # The photo file is written after the DB commit; its name is its hash (idempotent).
    d = photo_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{photo_sha}.{'jpeg' if photo[:3] == b'\xff\xd8\xff' else 'png'}"
    if not path.exists():
        path.write_bytes(photo)
    return {"checkpoint_id": cid, "kind": kind, "chain_seq": rec["seq"],
            "chain_head": env["hash"], "geofence": gf.as_dict(), "integrity": integ.as_dict(),
            "photo_reused": bool(reused)}


def _worse(a: str, b: str) -> str:
    order = {"pass": 0, "flag": 1, "fail": 2}
    return a if order[a] >= order[b] else b


def _notify_heads(conn, s, kind, cid, rec, env, photo_sha, geofence, integrity, source):
    """G11: both parties receive the chain head and photo hash at the same moment."""
    parties = conn.execute(
        "SELECT 'exporter' AS party, u.email FROM users u WHERE u.org_id = %s"
        " AND u.party = 'exporter'"
        " UNION ALL SELECT 'importer', i.email FROM importers i WHERE i.id = %s",
        (s["exporter_id"], s["importer_id"])).fetchall()
    if {p["party"] for p in parties} != {"exporter", "importer"}:
        # G11 is "both at once": without a recipient on each side the scan is not recorded.
        raise ScanRejected(409, "no_recipient", "both parties need an e-mail on file (G11)")
    body = (f"{kind.title()} scan recorded for shipment {s['id']} (checkpoint {cid}).\n"
            f"Logger chain head: {env['hash']} (seq {rec['seq']}).\n"
            f"Photo SHA-256: {photo_sha}.\n"
            f"Location: {source}; geofence {geofence}; integrity {integrity}.\n"
            "Keep this e-mail: anyone can later check that the evidence still has this head.")
    for p in parties:
        conn.execute("INSERT INTO outbox (id, shipment_id, to_party, to_email, kind, subject,"
                     " body) VALUES (%s, %s, %s, %s, 'scan_head', %s, %s)",
                     (new_id("msg"), s["id"], p["party"], p["email"],
                      f"[ColdProof] {kind.title()} scan - {s['id']}", body))


