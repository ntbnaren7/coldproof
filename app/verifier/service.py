"""Load a shipment's evidence from the database, run the pure verifier, record the outcome.

A run on a DELIVERED shipment is final: it is stored in `verifications` (append-only), written
to the audit ledger and moves the shipment to VERIFIED (pass) or MANUAL_REVIEW (review/fail,
G14). On any other state it is a preview: computed and shown, never stored, no transition.
"""

from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app import audit
from app.carrier import feed as carrier_feed
from app.ids import new_id
from app.state_machine import shipment_machine
from app.verifier.core import Config, DeviceInput, Inputs, Report, Scan, StoredRow, verify


POST_DELIVERY = {"VERIFIED", "MANUAL_REVIEW", "IN_REVIEW_WINDOW", "FINALISED", "SETTLED"}


class NotFound(Exception):
    pass


def load_inputs(conn: psycopg.Connection, shipment_id: str) -> tuple[Inputs, dict[str, Any]]:
    s = conn.execute("SELECT s.*, t.body_json AS terms_body FROM shipments s"
                     " LEFT JOIN terms t ON t.id = s.terms_id WHERE s.id = %s",
                     (shipment_id,)).fetchone()
    if s is None:
        raise NotFound(shipment_id)

    devices = []
    for d in conn.execute(
            "SELECT sd.device_id, sd.position, d.status, d.public_key_pem FROM shipment_devices sd"
            " LEFT JOIN devices d ON d.id = sd.device_id WHERE sd.shipment_id = %s"
            " ORDER BY sd.position", (shipment_id,)):
        rows = [StoredRow(seq=r["seq"], ts=r["ts"], type=r["type"], temp_mc=r["temp_mc"],
                          challenge_code=r["challenge_code"], prev_hash=r["prev_hash"],
                          hash=r["hash"], sig=r["sig"], raw_bytes=bytes(r["raw_bytes"]),
                          received_ts=int(r["received_at"].timestamp()))
                for r in conn.execute(
                    "SELECT * FROM readings WHERE shipment_id = %s AND device_id = %s"
                    " ORDER BY seq", (shipment_id, d["device_id"]))]
        conflicts = [r["seq"] for r in conn.execute(
            "SELECT DISTINCT seq FROM reading_conflicts WHERE shipment_id = %s AND device_id = %s"
            " ORDER BY seq", (shipment_id, d["device_id"]))]
        ledger = [r["payload_json"] for r in conn.execute(
            "SELECT payload_json FROM audit_log WHERE shipment_id = %s"
            " AND action = 'readings.ingested' AND payload_json->>'device_id' = %s ORDER BY seq",
            (shipment_id, d["device_id"]))]
        rejected = conn.execute(
            "SELECT count(*) AS n FROM ingest_rejections WHERE shipment_id = %s AND device_id = %s",
            (shipment_id, d["device_id"])).fetchone()["n"]
        devices.append(DeviceInput(device_id=d["device_id"], status=d["status"],
                                   public_key_pem=d["public_key_pem"], position=d["position"],
                                   rows=rows, conflicts=conflicts, ledger=ledger,
                                   rejected_uploads=rejected))

    scans = [Scan(kind=c["kind"], device_id=c["device_id"], chain_seq=c["chain_seq"],
                  chain_head=c["chain_head"], challenge_code=c["challenge_code"],
                  logger_ts=c["logger_ts"], server_ts=int(c["server_received_at"].timestamp()))
             for c in conn.execute("SELECT * FROM checkpoints WHERE shipment_id = %s",
                                   (shipment_id,))]
    guards = []
    # G7/G8 are recomputed from the airline records on every check (stored copies are the record
    # of what the final verification saw, never an input).
    for g in conn.execute("SELECT guardrail, result, detail_json FROM guardrail_results"
                          " WHERE shipment_id = %s AND guardrail NOT IN ('G7', 'G8')"
                          " ORDER BY id", (shipment_id,)):
        d = g["detail_json"] or {}
        why = None
        if g["guardrail"] == "G6":
            cp = conn.execute("SELECT geofence_json, integrity_json FROM checkpoints WHERE id = %s",
                              (d.get("checkpoint_id"),)).fetchone()
            if cp:
                bad = [s["code"] + ": " + s["reason"] for s in
                       (cp["integrity_json"] or {}).get("signals", []) if s["result"] != "pass"]
                gf = cp["geofence_json"] or {}
                if gf.get("result") != "pass":
                    bad.insert(0, "geofence: " + gf.get("reason", gf.get("result", "")))
                why = "; ".join(bad)[:300] or None
        if g["guardrail"] == "G5" and g["result"] != "pass":
            if d.get("exact_reuse_of"):
                why = "the photo is an exact copy of an earlier scan's photo"
            elif d.get("near_copy_of"):
                why = (f"the photo is a near copy ({d.get('distance_bits')} of 64 bits differ) "
                       "of an earlier scan's photo")
        guards.append({"guardrail": g["guardrail"], "result": g["result"],
                       "kind": d.get("kind"), "checkpoint_id": d.get("checkpoint_id"),
                       "why": why})
    tol = (s["terms_body"] or {}).get("carrier_scan_tolerance_s")
    cps = conn.execute("SELECT id, kind, awb_number, server_received_at FROM checkpoints"
                       " WHERE shipment_id = %s", (shipment_id,)).fetchall()
    guards += carrier_feed.checks_for(conn, s, cps, tol)
    inp = Inputs(shipment_id=shipment_id, guardrails=guards,
                 delivered=s["state"] == "DELIVERED" or s["state"] in POST_DELIVERY,
                 devices=devices, scans=scans, ledger_intact=audit.verify_chain(conn).ok,
                 config=Config.from_terms(s["terms_body"]))
    return inp, s


def run(conn: psycopg.Connection, shipment_id: str, actor: str) -> tuple[Report, str | None]:
    """Returns (report, verification_id or None for a preview)."""
    inp, s = load_inputs(conn, shipment_id)
    report = verify(inp)
    if s["state"] != "DELIVERED":
        return report, None

    vid = new_id("ver")
    with conn.transaction():
        conn.execute(
            "INSERT INTO verifications (id, shipment_id, verdict, failures_json, rules_version,"
            " checks_json, gaps_json, input_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (vid, shipment_id, report.verdict,
             Jsonb([f for f in report.as_dict()["findings"]]), report.rules_version,
             Jsonb(report.checks), Jsonb(report.gaps), report.input_hash))
        audit.append(conn, actor, "verification.run",
                     {"verification_id": vid, "verdict": report.verdict,
                      "input_hash": report.input_hash, "rules_version": report.rules_version,
                      "fails": sum(f.severity == "fail" for f in report.findings),
                      "reviews": sum(f.severity == "review" for f in report.findings),
                      "gaps": len(report.gaps)},
                     shipment_id=shipment_id)
        for g in inp.guardrails:
            if g.get("computed"):
                conn.execute("INSERT INTO guardrail_results (shipment_id, guardrail, result,"
                             " detail_json) VALUES (%s, %s, %s, %s)",
                             (shipment_id, g["guardrail"], g["result"], Jsonb({
                                 "checkpoint_id": g["checkpoint_id"], "kind": g["kind"],
                                 "why": g["why"], "verification_id": vid,
                                 **(g.get("detail") or {})})))
        trigger = "verify_pass" if report.verdict == "pass" else "verify_not_pass"
        shipment_machine.fire(conn, shipment_id, trigger, actor,
                              {"verification_id": vid, "verdict": report.verdict})
    return report, vid


def latest(conn: psycopg.Connection, shipment_id: str) -> dict | None:
    return conn.execute("SELECT * FROM verifications WHERE shipment_id = %s"
                        " ORDER BY at DESC, id DESC LIMIT 1", (shipment_id,)).fetchone()
