"""State machines for shipments (HANDOFF 13.1) and claims (13.2).

Only listed transitions are allowed. Every transition writes one audit entry in the same
transaction. Every rejected attempt (not listed, or a guard fails) is written to the audit log
on a separate connection, so the record survives the caller's rollback, and then raised.

Guards are small functions `(conn, row, ctx) -> str | None` (None = ok, str = reason).
Guards that need Stripe/verifier data are registered by those modules in later steps.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app import audit, db

log = logging.getLogger(__name__)

Guard = Callable[[psycopg.Connection, dict[str, Any], dict[str, Any]], str | None]


class TransitionError(Exception):
    pass


class IllegalTransition(TransitionError):
    pass


class GuardFailed(TransitionError):
    pass


@dataclass
class Machine:
    name: str                                   # "shipment" / "claim"
    table: str
    state_column: str
    transitions: dict[tuple[str, str], str]     # (from_state, trigger) -> to_state
    guards: dict[str, list[Guard]] = field(default_factory=dict)  # trigger -> guards

    def guard(self, trigger: str) -> Callable[[Guard], Guard]:
        """Decorator: register a guard for a trigger."""
        if trigger not in {t for _, t in self.transitions}:
            raise ValueError(f"unknown trigger {trigger!r} for {self.name}")

        def register(fn: Guard) -> Guard:
            self.guards.setdefault(trigger, []).append(fn)
            return fn
        return register

    def allowed_triggers(self, state: str) -> list[str]:
        return sorted(t for (s, t) in self.transitions if s == state)

    def fire(self, conn: psycopg.Connection, entity_id: str, trigger: str, actor: str,
             ctx: dict[str, Any] | None = None) -> str:
        """Apply `trigger` to the entity. Returns the new state or raises TransitionError."""
        ctx = ctx or {}
        with conn.transaction():
            row = conn.execute(
                f"SELECT * FROM {self.table} WHERE id = %s FOR UPDATE", (entity_id,)
            ).fetchone()
            if row is None:
                raise TransitionError(f"{self.name} {entity_id} not found")
            from_state = row[self.state_column]
            shipment_id = row["id"] if self.table == "shipments" else row.get("shipment_id")

            to_state = self.transitions.get((from_state, trigger))
            if to_state is None:
                reason = f"no transition from {from_state} on {trigger!r}"
                self._log_rejection(entity_id, shipment_id, from_state, trigger, actor, reason)
                raise IllegalTransition(reason)

            for g in self.guards.get(trigger, []):
                reason = g(conn, row, ctx)
                if reason:
                    self._log_rejection(entity_id, shipment_id, from_state, trigger, actor,
                                        f"guard {g.__name__}: {reason}")
                    raise GuardFailed(reason)

            conn.execute(
                f"UPDATE {self.table} SET {self.state_column} = %s WHERE id = %s",
                (to_state, entity_id),
            )
            audit.append(conn, actor, f"{self.name}.transition", {
                "id": entity_id, "from": from_state, "to": to_state, "trigger": trigger,
            }, shipment_id=shipment_id)
        return to_state

    def _log_rejection(self, entity_id: str, shipment_id: str | None, from_state: str,
                       trigger: str, actor: str, reason: str) -> None:
        payload = {"id": entity_id, "from": from_state, "trigger": trigger, "reason": reason}
        action = f"{self.name}.transition_rejected"
        try:
            with db.connect() as side:
                # If the caller's own transaction already holds the audit lock, waiting would
                # deadlock; time out and record in the fallback table instead.
                side.execute("SET lock_timeout = '1s'")
                try:
                    audit.append(side, actor, action, payload, shipment_id=shipment_id)
                except psycopg.errors.LockNotAvailable:
                    side.rollback()
                    side.execute(
                        "INSERT INTO transition_rejections (shipment_id, actor, action,"
                        " payload_json) VALUES (%s, %s, %s, %s)",
                        (shipment_id, actor, action, Jsonb(payload)))
                side.commit()
        except psycopg.Error:
            log.critical("could not record rejected transition: %s", payload)


# --- Shipment ----------------------------------------------------------------------------

SHIPMENT_STATES = [
    "DRAFT", "TERMS_PROPOSED", "TERMS_APPROVED", "QUOTED", "ACCEPTED", "DEPOSIT_PAID",
    "IN_EXPORTER_LEG", "IN_CARRIER_LEG", "IN_IMPORTER_LEG", "DELIVERED", "VERIFIED",
    "MANUAL_REVIEW", "IN_REVIEW_WINDOW", "FINALISED", "SETTLED", "CANCELLED",
]

_CANCELLABLE = ["DRAFT", "TERMS_PROPOSED", "TERMS_APPROVED", "QUOTED", "ACCEPTED", "DEPOSIT_PAID"]

shipment_machine = Machine(
    name="shipment",
    table="shipments",
    state_column="state",
    transitions={
        ("DRAFT", "propose_terms"): "TERMS_PROPOSED",
        ("TERMS_PROPOSED", "approve_terms"): "TERMS_APPROVED",
        ("TERMS_APPROVED", "finalise_quote"): "QUOTED",
        ("QUOTED", "accept"): "ACCEPTED",
        ("ACCEPTED", "deposit_paid"): "DEPOSIT_PAID",
        ("DEPOSIT_PAID", "dispatch_scan"): "IN_EXPORTER_LEG",
        ("IN_EXPORTER_LEG", "handover_scan"): "IN_CARRIER_LEG",
        ("IN_CARRIER_LEG", "collection_scan"): "IN_IMPORTER_LEG",
        ("IN_IMPORTER_LEG", "delivery_scan"): "DELIVERED",
        ("DELIVERED", "verify_pass"): "VERIFIED",
        ("DELIVERED", "verify_not_pass"): "MANUAL_REVIEW",   # fail/review or any guardrail fail (G14)
        ("VERIFIED", "rules_done"): "IN_REVIEW_WINDOW",
        ("VERIFIED", "rules_need_review"): "MANUAL_REVIEW",  # e.g. deposit > adjusted total
        ("IN_REVIEW_WINDOW", "review_window_end"): "FINALISED",
        ("IN_REVIEW_WINDOW", "formal_query"): "MANUAL_REVIEW",
        ("MANUAL_REVIEW", "manual_signoff"): "FINALISED",
        ("FINALISED", "invoice_paid"): "SETTLED",
        **{(s, "cancel"): "CANCELLED" for s in _CANCELLABLE},
    },
)
assert set(SHIPMENT_STATES) == {s for pair in shipment_machine.transitions.items()
                                for s in (pair[0][0], pair[1])}


def _terms_row(conn: psycopg.Connection, shipment: dict[str, Any]) -> dict[str, Any] | None:
    if not shipment["terms_id"]:
        return None
    return conn.execute("SELECT * FROM terms WHERE id = %s", (shipment["terms_id"],)).fetchone()


@shipment_machine.guard("approve_terms")
def terms_hashed_and_approved(conn, shipment, ctx):
    t = _terms_row(conn, shipment)
    if t is None:
        return "no terms attached"
    if not t["canonical_hash"] or t["approved_at"] is None:
        return "terms not hashed and approved"
    return None


@shipment_machine.guard("accept")
def accepted_hash_matches(conn, shipment, ctx):
    t = _terms_row(conn, shipment)
    if t is None or t["accepted_at"] is None:
        return "terms not accepted"
    if t["accepted_hash"] != t["canonical_hash"]:
        return "accepted hash differs from frozen terms hash"
    return None


# Which party must make each scan (G13).
SCAN_PARTY = {"dispatch": "exporter", "handover": "forwarder",
              "collection": "importer", "delivery": "importer"}


def _scan_guard(kind: str) -> Guard:
    def guard(conn, shipment, ctx):
        cp = conn.execute(
            "SELECT c.*, u.party FROM checkpoints c JOIN users u ON u.id = c.user_id"
            " WHERE c.shipment_id = %s AND c.kind = %s", (shipment["id"], kind),
        ).fetchone()
        if cp is None:
            return f"no {kind} checkpoint recorded"
        if cp["party"] != SCAN_PARTY[kind]:
            return f"{kind} scanned by {cp['party']}, must be {SCAN_PARTY[kind]}"
        if kind == "handover" and not cp["awb_number"]:
            return "handover scan has no AWB number"
        if kind == "dispatch":
            dev = conn.execute("SELECT status FROM devices WHERE id = %s",
                               (cp["device_id"],)).fetchone()
            if dev is None or dev["status"] != "active":
                return "logger is not an active registered device"
        return None
    guard.__name__ = f"{kind}_scan_valid"
    return guard


for _kind in SCAN_PARTY:
    shipment_machine.guard(f"{_kind}_scan")(_scan_guard(_kind))


# --- Claim ---------------------------------------------------------------------------------

claim_machine = Machine(
    name="claim",
    table="claims",
    state_column="status",
    transitions={
        ("OPEN", "draft"): "DRAFTED",
        ("DRAFTED", "send"): "SENT",
        ("SENT", "close"): "CLOSED",
        ("OPEN", "expire"): "EXPIRED",
        ("DRAFTED", "expire"): "EXPIRED",
    },
)
