"""Test helpers: signed chains, stored rows and scans, built the way ingest + scans build them."""

import time
from pathlib import Path

from app import chain
from app.canonical import canonical, sha256_hex
from app.verifier.core import KINDS, Config, DeviceInput, Inputs, Scan, StoredRow
from logger_sim import scenario
from logger_sim.device import Logger

SCEN = Path(__file__).resolve().parent.parent / "logger_sim" / "scenarios"
DAY = 86_400


def past(sc: dict, days: int = 30) -> dict:
    """Scenario files use fixed demo dates; move them safely into the past for ingest tests."""
    return scenario.end_at(sc, int(time.time()) - days * DAY)


def gen(logger: Logger, name: str, *, shipment_id: str = "shp_demo", days_ago: int = 30,
        mutate=None) -> list[dict]:
    sc = past(scenario.load(SCEN / f"{name}.yaml"), days_ago)
    sc["shipment_id"] = shipment_id
    sc["device_id"] = logger.device_id
    if mutate:
        mutate(sc)
    return scenario.run(sc, logger)


def chain_from(logger: Logger, shipment_id: str, events: list[tuple[int, str, int | str]]):
    """Explicit chain: events are (ts, 'reading', temp_mC) or (ts, 'checkpoint', kind)."""
    logger.start(shipment_id, force=True)
    for ts, typ, val in events:
        if typ == "reading":
            logger.read(shipment_id, val, ts)
        else:
            logger.sign_challenge(shipment_id, f"OFFLINE-{val.upper()}", ts)
    return logger.envelopes(shipment_id)


def rows_of(envs: list[dict], received_lag_s: int = 60) -> list[StoredRow]:
    out = []
    for e in envs:
        r = e["record"]
        out.append(StoredRow(seq=r["seq"], ts=r["ts"], type=r["type"], temp_mc=r["temp_mC"],
                             challenge_code=r["challenge_code"], prev_hash=r["prev_hash"],
                             hash=e["hash"], sig=e["sig"], raw_bytes=canonical(e),
                             received_ts=r["ts"] + received_lag_s))
    return out


def scans_of(envs: list[dict], device_id: str, server_lag_s: int = 20) -> list[Scan]:
    out = []
    for e in envs:
        r = e["record"]
        if r["type"] == "checkpoint" and r["challenge_code"].startswith("OFFLINE-"):
            kind = r["challenge_code"].removeprefix("OFFLINE-").lower()
            out.append(Scan(kind=kind, device_id=device_id, chain_seq=r["seq"],
                            chain_head=e["hash"], challenge_code=r["challenge_code"],
                            logger_ts=r["ts"], server_ts=r["ts"] + server_lag_s))
    assert sorted(s.kind for s in out) == sorted(KINDS)
    return out


def ledger_of(rows: list[StoredRow]) -> list[dict]:
    """The readings.ingested entry ingest would have written for these rows."""
    rows = sorted(rows, key=lambda r: r.seq)
    return [{"seqs": [r.seq for r in rows],
             "hashes_sha256": sha256_hex("\n".join(r.hash for r in rows).encode())}] if rows else []


def device(logger: Logger, envs: list[dict], *, status="active", position="core",
           rows=None, **kw) -> DeviceInput:
    rows = rows if rows is not None else rows_of(envs)
    kw.setdefault("ledger", ledger_of(rows))
    return DeviceInput(device_id=logger.device_id, status=status,
                       public_key_pem=logger.public_key(), position=position, rows=rows, **kw)


def inputs(logger: Logger, envs: list[dict], *, delivered=True, scans=None, devices=None,
           config=None, shipment_id="shp_demo", **dev_kw) -> Inputs:
    return Inputs(shipment_id=shipment_id, delivered=delivered,
                  devices=devices if devices is not None else [device(logger, envs, **dev_kw)],
                  scans=scans if scans is not None else scans_of(envs, logger.device_id),
                  config=config or Config())


def reseal(env: dict, logger: Logger, **changes) -> dict:
    """Re-sign a changed record with the device key (what only the logger itself can do)."""
    rec = {**env["record"], **changes}
    return chain.seal(rec, logger._key())


# --- database stand-ins for later steps ---------------------------------------------------------

def record_scans(conn, envs, *, lag_s=20, feed=True):
    """Stand-in for step 7's live scans: one checkpoints row per OFFLINE-<KIND> record, plus the
    mock airline feed for the trip (G7/G8) unless feed=False."""
    party_user = {"dispatch": "usr_exporter", "handover": "usr_forwarder",
                  "collection": "usr_importer", "delivery": "usr_importer"}
    for e in envs:
        r = e["record"]
        if r["type"] != "checkpoint":
            continue
        kind = r["challenge_code"].removeprefix("OFFLINE-").lower()
        conn.execute(
            "INSERT INTO checkpoints (id, shipment_id, kind, device_id, chain_seq, chain_head,"
            " logger_ts, challenge_code, user_id, server_received_at, awb_number)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s), %s)",
            (f"chk_{kind}", r["shipment_id"], kind, r["device_id"], r["seq"], e["hash"], r["ts"],
             r["challenge_code"], party_user[kind], r["ts"] + lag_s,
             "176-12345675" if kind == "handover" else None))
    dispatch = [e["record"]["ts"] for e in envs if e["record"]["type"] == "checkpoint"
                and e["record"]["challenge_code"] == "OFFLINE-DISPATCH"]
    if dispatch and feed:
        from app.carrier import feed as carrier_feed
        carrier_feed.insert_mock_feed(conn, "176-12345675", dispatch[0], source="airline_test")
    conn.execute("UPDATE shipments SET state = 'DELIVERED' WHERE id = 'shp_demo'")
    conn.commit()


def attach_terms(conn, body: dict, *, accepted=True, shipment_id="shp_demo",
                 awb="176-12345675") -> str:
    """Stand-in for step 6: frozen, approved and accepted terms at their exact hash."""
    from app.canonical import canonical, canonical_hash
    from psycopg.types.json import Jsonb
    h = canonical_hash(body)
    tid = f"trm_{shipment_id}"
    conn.execute(
        "INSERT INTO terms (id, shipment_id, version, body_json, body_canonical, canonical_hash,"
        " approved_by, approved_at) VALUES (%s, %s, 1, %s, %s, %s, 'usr_exporter', now())",
        (tid, shipment_id, Jsonb(body), canonical(body).decode(), h))
    if accepted:
        conn.execute("UPDATE terms SET accepted_by = 'usr_importer', accepted_at = now(),"
                     " accepted_hash = canonical_hash WHERE id = %s", (tid,))
    conn.execute("UPDATE shipments SET terms_id = %s, awb_number = %s WHERE id = %s",
                 (tid, awb, shipment_id))
    conn.commit()
    return tid



def as_user(client, user_id: str):
    """Sign the test client in as a seeded user (signed session cookie)."""
    from app import auth
    client.cookies.set(auth.COOKIE, auth.make_session(user_id))
    return client


def camera_jpeg(seed: bytes | None = None) -> bytes:
    """A real, decodable JPEG with a random pattern: unlike any other photo (G5)."""
    import io
    import os
    from PIL import Image
    im = Image.frombytes("L", (8, 8), (seed or os.urandom(64))[:64].ljust(64, b"\0"))
    out = io.BytesIO()
    im.resize((320, 240), Image.Resampling.NEAREST).convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()

