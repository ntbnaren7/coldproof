from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app import audit
from app.canonical import canonical, canonical_hash
from app.models.shipments import InvalidShipment, create_shipment
from app.state_machine import (SHIPMENT_STATES, GuardFailed, IllegalTransition, claim_machine,
                               shipment_machine)

SID = "shp_demo"
NOW = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)


def state(conn, sid=SID):
    return conn.execute("SELECT state FROM shipments WHERE id = %s", (sid,)).fetchone()["state"]


def audit_actions(conn):
    return [r["action"] for r in conn.execute("SELECT action FROM audit_log ORDER BY seq")]


def attach_terms(conn, approved=True, accepted_hash=None):
    body = {"schema": "coldproof.terms.v1", "range_mC": {"min": 0, "max": 4000}}
    h = canonical_hash(body)
    conn.execute(
        "INSERT INTO terms (id, shipment_id, version, body_json, body_canonical, canonical_hash,"
        " approved_by, approved_at) VALUES ('trm_1', %s, 1, %s, %s, %s, %s, %s)",
        (SID, Jsonb(body), canonical(body).decode(), h,
         "usr_exporter" if approved else None, NOW if approved else None))
    conn.execute("UPDATE shipments SET terms_id = 'trm_1' WHERE id = %s", (SID,))
    conn.commit()
    return h


def accept_terms(conn, h):
    conn.execute("UPDATE terms SET accepted_by = 'usr_importer', accepted_at = %s,"
                 " accepted_hash = %s WHERE id = 'trm_1'", (NOW, h))
    conn.commit()


def add_device(conn, status="active"):
    conn.execute("INSERT INTO devices (id, public_key_pem, status) VALUES ('lg-0007', 'PEM', %s)",
                 (status,))
    conn.commit()


def add_checkpoint(conn, kind, user, awb=None, seq=0):
    conn.execute(
        "INSERT INTO checkpoints (id, shipment_id, kind, device_id, chain_seq, chain_head,"
        " logger_ts, challenge_code, user_id, awb_number)"
        " VALUES (%s, %s, %s, 'lg-0007', %s, 'head', 0, 'code', %s, %s)",
        (f"cp_{kind}", SID, kind, seq, user, awb))
    conn.commit()


def force_state(owner_conn, s, sid=SID):
    owner_conn.execute("UPDATE shipments SET state = %s WHERE id = %s", (s, sid))


# --- happy path ---------------------------------------------------------------------------

def test_full_lifecycle_to_settled(conn):
    fire = lambda trig: shipment_machine.fire(conn, SID, trig, "test")  # noqa: E731
    assert state(conn) == "DRAFT"
    assert fire("propose_terms") == "TERMS_PROPOSED"
    h = attach_terms(conn)
    assert fire("approve_terms") == "TERMS_APPROVED"
    assert fire("finalise_quote") == "QUOTED"
    accept_terms(conn, h)
    assert fire("accept") == "ACCEPTED"
    assert fire("deposit_paid") == "DEPOSIT_PAID"
    add_device(conn)
    add_checkpoint(conn, "dispatch", "usr_exporter", seq=1)
    assert fire("dispatch_scan") == "IN_EXPORTER_LEG"
    add_checkpoint(conn, "handover", "usr_forwarder", awb="176-12345675", seq=2)
    assert fire("handover_scan") == "IN_CARRIER_LEG"
    add_checkpoint(conn, "collection", "usr_importer", seq=3)
    assert fire("collection_scan") == "IN_IMPORTER_LEG"
    add_checkpoint(conn, "delivery", "usr_importer", seq=4)
    assert fire("delivery_scan") == "DELIVERED"
    assert fire("verify_pass") == "VERIFIED"
    assert fire("rules_done") == "IN_REVIEW_WINDOW"
    assert fire("review_window_end") == "FINALISED"
    assert fire("invoice_paid") == "SETTLED"
    conn.commit()

    rows = conn.execute("SELECT payload_json FROM audit_log WHERE action = 'shipment.transition'"
                        " ORDER BY seq").fetchall()
    path = [r["payload_json"]["to"] for r in rows]
    assert path[0] == "TERMS_PROPOSED" and path[-1] == "SETTLED" and len(path) == 13
    assert audit.verify_chain(conn).ok


def test_review_and_query_paths(conn, owner_conn):
    force_state(owner_conn, "DELIVERED")
    assert shipment_machine.fire(conn, SID, "verify_not_pass", "verifier") == "MANUAL_REVIEW"
    assert shipment_machine.fire(conn, SID, "manual_signoff", "admin") == "FINALISED"
    force_state(owner_conn, "IN_REVIEW_WINDOW")
    assert shipment_machine.fire(conn, SID, "formal_query", "usr_importer") == "MANUAL_REVIEW"


# --- illegal transitions ------------------------------------------------------------------

def test_illegal_transition_raises_and_is_logged(conn):
    with pytest.raises(IllegalTransition):
        shipment_machine.fire(conn, SID, "invoice_paid", "attacker")
    conn.rollback()  # caller rolls back; the rejection record must survive
    assert state(conn) == "DRAFT"
    last = conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
    assert last["action"] == "shipment.transition_rejected"
    assert last["actor"] == "attacker"
    assert last["payload_json"]["trigger"] == "invoice_paid"
    assert audit.verify_chain(conn).ok


def test_rejection_logged_even_inside_outer_transaction(conn):
    with pytest.raises(IllegalTransition):
        with conn.transaction():
            audit.append(conn, "test", "outer.work", {})  # outer tx now holds the audit lock
            shipment_machine.fire(conn, SID, "delivery_scan", "test")
    # Outer work rolled back. The audit lock was held, so the rejection went to the fallback table.
    assert "outer.work" not in audit_actions(conn)
    fb = conn.execute("SELECT * FROM transition_rejections").fetchall()
    assert len(fb) == 1 and fb[0]["payload_json"]["trigger"] == "delivery_scan"
    assert audit.verify_chain(conn).ok


ALL_TRIGGERS = sorted({t for _, t in shipment_machine.transitions})


@pytest.mark.parametrize("from_state", SHIPMENT_STATES)
def test_every_unlisted_transition_is_rejected(conn, owner_conn, from_state):
    force_state(owner_conn, from_state)
    for trig in ALL_TRIGGERS:
        if (from_state, trig) in shipment_machine.transitions:
            continue
        with pytest.raises(IllegalTransition):
            shipment_machine.fire(conn, SID, trig, "test")
        conn.rollback()
        assert state(conn) == from_state


def test_cancel_only_before_dispatch(conn, owner_conn):
    for s in ["DRAFT", "QUOTED", "DEPOSIT_PAID"]:
        force_state(owner_conn, s)
        assert shipment_machine.fire(conn, SID, "cancel", "usr_exporter") == "CANCELLED"
    for s in ["IN_EXPORTER_LEG", "DELIVERED", "SETTLED", "CANCELLED"]:
        force_state(owner_conn, s)
        with pytest.raises(IllegalTransition):
            shipment_machine.fire(conn, SID, "cancel", "usr_exporter")
        conn.rollback()


# --- guards -------------------------------------------------------------------------------

def test_approve_requires_hashed_approved_terms(conn, owner_conn):
    force_state(owner_conn, "TERMS_PROPOSED")
    with pytest.raises(GuardFailed, match="no terms"):
        shipment_machine.fire(conn, SID, "approve_terms", "usr_exporter")
    conn.rollback()
    attach_terms(conn, approved=False)
    with pytest.raises(GuardFailed, match="not hashed and approved"):
        shipment_machine.fire(conn, SID, "approve_terms", "usr_exporter")
    conn.rollback()
    assert audit_actions(conn).count("shipment.transition_rejected") == 2


def test_accept_requires_exact_hash(conn, owner_conn):
    attach_terms(conn)
    force_state(owner_conn, "QUOTED")
    accept_terms(conn, "0" * 64)
    with pytest.raises(GuardFailed, match="hash differs"):
        shipment_machine.fire(conn, SID, "accept", "usr_importer")
    conn.rollback()
    assert state(conn) == "QUOTED"


def test_handover_must_be_forwarder_with_awb(conn, owner_conn):
    add_device(conn)
    force_state(owner_conn, "IN_EXPORTER_LEG")
    with pytest.raises(GuardFailed, match="no handover checkpoint"):
        shipment_machine.fire(conn, SID, "handover_scan", "usr_exporter")
    conn.rollback()
    add_checkpoint(conn, "handover", "usr_exporter", awb="176-12345675")  # wrong party (G13)
    with pytest.raises(GuardFailed, match="must be forwarder"):
        shipment_machine.fire(conn, SID, "handover_scan", "usr_exporter")
    conn.rollback()
    owner_conn.execute("UPDATE checkpoints SET user_id = 'usr_forwarder', awb_number = NULL")
    with pytest.raises(GuardFailed, match="no AWB"):
        shipment_machine.fire(conn, SID, "handover_scan", "usr_forwarder")
    conn.rollback()


def test_dispatch_rejects_revoked_logger(conn, owner_conn):
    add_device(conn, status="revoked")
    add_checkpoint(conn, "dispatch", "usr_exporter")
    force_state(owner_conn, "DEPOSIT_PAID")
    with pytest.raises(GuardFailed, match="not an active"):
        shipment_machine.fire(conn, SID, "dispatch_scan", "usr_exporter")
    conn.rollback()


# --- creation guard + frozen terms --------------------------------------------------------

@pytest.mark.parametrize("value, currency", [(0, "usd"), (-5, "usd"), (8000.0, "usd"),
                                             (800000, "us"), (800000, "")])
def test_create_requires_value_and_currency(conn, value, currency):
    with pytest.raises(InvalidShipment):
        create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                        goods_value_minor=value, currency=currency, actor="test")


def test_frozen_terms_cannot_change(conn):
    h = attach_terms(conn)
    accept_terms(conn, h)
    for sql in ("UPDATE terms SET body_json = '{}'",
                "UPDATE terms SET canonical_hash = 'x'",
                "UPDATE terms SET accepted_hash = 'x'",
                "DELETE FROM terms"):
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute(sql)
        conn.rollback()


# --- claims -------------------------------------------------------------------------------

def test_claim_machine(conn, owner_conn):
    conn.execute("INSERT INTO claims (id, shipment_id, leg, bearer, against, deadline_at)"
                 " VALUES ('clm_1', %s, 'carrier', 'importer', 'airline', %s)",
                 (SID, NOW + timedelta(days=14)))
    conn.commit()
    assert claim_machine.fire(conn, "clm_1", "draft", "claims_agent") == "DRAFTED"
    assert claim_machine.fire(conn, "clm_1", "send", "usr_importer") == "SENT"
    with pytest.raises(IllegalTransition):
        claim_machine.fire(conn, "clm_1", "expire", "job")
    conn.rollback()
    assert claim_machine.fire(conn, "clm_1", "close", "usr_importer") == "CLOSED"
    conn.commit()
    last = conn.execute("SELECT shipment_id FROM audit_log WHERE action = 'claim.transition'"
                        " ORDER BY seq DESC LIMIT 1").fetchone()
    assert last["shipment_id"] == SID
