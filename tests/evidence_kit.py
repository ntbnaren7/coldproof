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
