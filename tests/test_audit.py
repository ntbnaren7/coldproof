import psycopg
import pytest

from app import audit


def _fill(conn, n=5):
    for i in range(n):
        audit.append(conn, "test", "test.event", {"i": i, "note": "x"}, shipment_id="shp_demo")
    conn.commit()


def test_chain_verifies(conn):
    _fill(conn)
    check = audit.verify_chain(conn)
    assert check.ok, check.reason
    assert check.entries >= 5  # seed writes entries too


def test_seq_is_gapless_and_linked(conn):
    _fill(conn, 3)
    rows = conn.execute("SELECT seq, prev_hash, hash FROM audit_log ORDER BY seq").fetchall()
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    assert rows[0]["prev_hash"] == audit.GENESIS_HASH
    for a, b in zip(rows, rows[1:]):
        assert b["prev_hash"] == a["hash"]


def test_floats_rejected_before_write(conn):
    before = conn.execute("SELECT count(*) AS n FROM audit_log").fetchone()["n"]
    with pytest.raises(TypeError):
        audit.append(conn, "test", "bad", {"amount": 6.4})
    conn.rollback()
    assert conn.execute("SELECT count(*) AS n FROM audit_log").fetchone()["n"] == before


def test_app_role_cannot_update_or_delete(conn):
    _fill(conn, 1)
    for sql in ("UPDATE audit_log SET actor = 'evil' WHERE seq = 1",
                "DELETE FROM audit_log WHERE seq = 1",
                "TRUNCATE audit_log"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
        conn.rollback()


def test_trigger_blocks_even_owner(conn, owner_conn):
    _fill(conn, 1)
    with pytest.raises(psycopg.errors.RaiseException):
        owner_conn.execute("UPDATE audit_log SET actor = 'evil' WHERE seq = 1")


@pytest.mark.parametrize("tamper_sql, reason_fragment", [
    ("UPDATE audit_log SET payload_json = jsonb_set(payload_json, '{note}', '\"y\"') WHERE seq = 3",
     "payload"),
    ("UPDATE audit_log SET actor = 'someone_else' WHERE seq = 3", "entry hash"),
    ("UPDATE audit_log SET at = at + interval '1 second' WHERE seq = 3", "entry hash"),
    ("DELETE FROM audit_log WHERE seq = 3", "expected seq"),
])
def test_insider_tampering_breaks_chain(conn, owner_conn, tamper_sql, reason_fragment):
    """A superuser disables the trigger and edits a row: verification must catch it."""
    _fill(conn, 5)
    assert audit.verify_chain(conn).ok
    owner_conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    try:
        owner_conn.execute(tamper_sql)
    finally:
        owner_conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")
    check = audit.verify_chain(conn)
    assert not check.ok
    assert check.bad_seq == (4 if "DELETE" in tamper_sql else 3)
    assert reason_fragment in check.reason


def test_rewriting_a_row_and_its_hash_breaks_the_next_link(conn, owner_conn):
    """Even recomputing the edited row's own hash cannot hide it: the next row points at the old hash."""
    _fill(conn, 5)
    row = conn.execute("SELECT * FROM audit_log WHERE seq = 3").fetchone()
    new_payload = dict(row["payload_json"], note="rewritten")
    from app.canonical import canonical_hash
    ph = canonical_hash(new_payload)
    h = audit._entry_hash(3, row["shipment_id"], row["actor"], row["action"], ph,
                          row["prev_hash"], row["at"])
    owner_conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    try:
        owner_conn.execute(
            "UPDATE audit_log SET payload_json = %s, payload_hash = %s, hash = %s WHERE seq = 3",
            (psycopg.types.json.Jsonb(new_payload), ph, h))
    finally:
        owner_conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")
    check = audit.verify_chain(conn)
    assert not check.ok and check.bad_seq == 4
