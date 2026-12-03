"""Run the rules engine on a VERIFIED shipment and record the result once (HANDOFF 10.2, 13.1).

Refuses unless:
  * the shipment is VERIFIED and its latest stored verification passed,
  * the evidence today still hashes to exactly what that verification saw (input_hash),
  * the terms are frozen, accepted at their exact hash, and the stored hash still matches the
    body (rule 7, 8),
so a number on the invoice can always be traced to signed readings (rule 10).
Writes adjustment + legs + claims + one audit entry, then fires rules_done (or
rules_need_review when the engine asks for a person, rule 5). Running it again returns the
stored adjustment; it never recomputes over a recorded result.
"""

from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app import audit
from app.canonical import canonical_hash
from app.ids import new_id
from app.rules import engine
from app.rules import terms as terms_mod
from app.state_machine import shipment_machine
from app.verifier import service as verifier

KINDS = ("dispatch", "handover", "collection", "delivery")


class RulesRefused(Exception):
    pass


def existing(conn: psycopg.Connection, shipment_id: str) -> dict | None:
    return conn.execute("SELECT * FROM adjustments WHERE shipment_id = %s",
                        (shipment_id,)).fetchone()


def _accepted_terms(conn, s) -> dict:
    if not s["terms_id"]:
        raise RulesRefused("no terms attached")
    t = conn.execute("SELECT * FROM terms WHERE id = %s", (s["terms_id"],)).fetchone()
    if t["accepted_at"] is None or t["accepted_hash"] != t["canonical_hash"]:
        raise RulesRefused("terms not accepted at their exact hash")
    if canonical_hash(t["body_json"]) != t["canonical_hash"]:
        raise RulesRefused("stored terms body no longer matches its hash")
    problems = terms_mod.validate(t["body_json"])
    if problems:
        raise RulesRefused("terms invalid: " + "; ".join(problems))
    return t


def run(conn: psycopg.Connection, shipment_id: str, actor: str) -> tuple[dict, bool]:
    """Returns (adjustment row, created). A refusal on a VERIFIED shipment moves it to
    MANUAL_REVIEW (G14: a person decides), so it can never sit in VERIFIED forever."""
    try:
        return _run(conn, shipment_id, actor)
    except RulesRefused as e:
        conn.rollback()
        s = conn.execute("SELECT state FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
        if s and s["state"] == "VERIFIED":
            with conn.transaction():
                audit.append(conn, actor, "rules.refused", {"reason": str(e)[:500]},
                             shipment_id=shipment_id)
                shipment_machine.fire(conn, shipment_id, "rules_need_review", actor,
                                      {"reason": str(e)[:500]})
            conn.commit()
        raise


def _run(conn: psycopg.Connection, shipment_id: str, actor: str) -> tuple[dict, bool]:
    prior = existing(conn, shipment_id)
    if prior:
        return prior, False
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (shipment_id,)).fetchone()
    if s is None:
        raise verifier.NotFound(shipment_id)
    if s["state"] != "VERIFIED":
        raise RulesRefused(f"rules run only on VERIFIED shipments (state {s['state']})")
    t = _accepted_terms(conn, s)

    ver = verifier.latest(conn, shipment_id)
    if ver is None or ver["verdict"] != "pass":
        raise RulesRefused("no passing verification on record")
    inp, _ = verifier.load_inputs(conn, shipment_id)
    report = verifier.verify(inp)
    if report.verdict != "pass" or report.input_hash != ver["input_hash"]:
        raise RulesRefused("evidence changed since it was verified")

    scans = {sc.kind: sc for sc in inp.scans}
    cuts = engine.Cuts(**{k: scans[k].logger_ts for k in KINDS})
    cp = {c["kind"]: c for c in conn.execute(
        "SELECT id, kind, server_received_at FROM checkpoints WHERE shipment_id = %s",
        (shipment_id,))}
    series = [engine.DeviceSeries(d.device_id, [(r.ts, r.temp_mc) for r in
                                                sorted(d.rows, key=lambda r: r.seq)
                                                if r.type == "reading"])
              for d in inp.devices]
    try:
        result = engine.compute(t["body_json"], series, cuts,
                                int(cp["delivery"]["server_received_at"].timestamp()))
    except engine.RulesError as e:
        raise RulesRefused(str(e)) from e
    facts = result.facts()

    aid = new_id("adj")
    leg_cp = {"exporter": ("dispatch", "handover"), "carrier": ("handover", "collection"),
              "importer": ("collection", "delivery")}
    with conn.transaction():
        # Serialise concurrent runs: the second one sees the first one's row and returns it.
        conn.execute("SELECT id FROM shipments WHERE id = %s FOR UPDATE", (shipment_id,))
        prior = existing(conn, shipment_id)
        if prior:
            return prior, False
        row = conn.execute(
            "INSERT INTO adjustments (id, shipment_id, leg_metrics_json, tier, pct_bp,"
            " discount_minor, explanation_facts_json, rules_version, input_hash, terms_hash,"
            " verification_id, deposit_minor, balance_minor, exporter_mdm, needs_manual_review)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (aid, shipment_id, Jsonb(facts["legs"]), result.tier_index, result.pct_bp,
             result.discount_minor, Jsonb(facts), result.rules_version, result.input_hash,
             t["canonical_hash"], ver["id"], result.deposit_minor, result.balance_minor,
             result.exporter_mdm, result.needs_manual_review)).fetchone()
        for leg, m in result.legs.items():
            a, b = leg_cp[leg]
            conn.execute(
                "INSERT INTO legs (shipment_id, leg, start_checkpoint_id, end_checkpoint_id,"
                " bearer, start_ts, end_ts, device_id, measured_mdm, gap_mdm, counted_s, peak_mc)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (shipment_id, leg, cp[a]["id"], cp[b]["id"], m.bearer, m.start_ts, m.end_ts,
                 m.device_id, m.measured_mdm, m.gap_mdm, m.counted_s, m.peak_mC))
        claim_ids: list[str] = []
        for c in result.claims:
            cid = new_id("clm")
            conn.execute(
                "INSERT INTO claims (id, shipment_id, leg, bearer, against, awb_number,"
                " deadline_at, measured_mdm, adjustment_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, to_timestamp(%s), %s, %s)",
                (cid, shipment_id, c.leg, c.bearer, c.against, s["awb_number"], c.deadline_ts,
                 c.measured_mdm, aid))
            claim_ids.append(cid)
        audit.append(conn, actor, "rules.applied", {
            "adjustment_id": aid, "rules_version": result.rules_version,
            "input_hash": result.input_hash, "terms_hash": t["canonical_hash"],
            "verification_id": ver["id"], "facts_hash": canonical_hash(facts),
            "tier": result.tier_index, "pct_bp": result.pct_bp,
            "discount_minor": result.discount_minor, "balance_minor": result.balance_minor,
            "claims": claim_ids, "needs_manual_review": result.needs_manual_review,
        }, shipment_id=shipment_id)
        trigger = "rules_need_review" if result.needs_manual_review else "rules_done"
        shipment_machine.fire(conn, shipment_id, trigger, actor, {"adjustment_id": aid})
        if trigger == "rules_done":
            from app.billing import finalise
            finalise.open_review_window(conn, shipment_id, t["body_json"]["review_window_s"])
    return row, True


def summary(conn: psycopg.Connection, shipment_id: str) -> dict[str, Any] | None:
    """Stored pricing for the shipment page (nothing recomputed)."""
    adj = existing(conn, shipment_id)
    if adj is None:
        return None
    claims = conn.execute("SELECT * FROM claims WHERE shipment_id = %s ORDER BY created_at",
                          (shipment_id,)).fetchall()
    return {"adjustment": adj, "facts": adj["explanation_facts_json"], "claims": claims}
