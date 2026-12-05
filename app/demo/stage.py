"""Stage a fresh demo run (step 13).  uv run python -m app.demo.stage [--tag run2] [--keep-old]

1. Checks the exporter's Stripe key answers (nothing changes if it does not).
2. Creates one fresh set on the demo lane with the demo parties, each with a new air waybill
   when its replay runs (so no airline record is shared with an old run):

     shp_<tag>_a        DRAFT     live: upload the PO, AI draft, approve, quote, accept, pay
     shp_<tag>_a_backup ACCEPTED  Case A with the standard terms, if the live drafting is skipped
     shp_<tag>_b        ACCEPTED  Case B (warm on the apron after handover): airline claim
     shp_<tag>_tamper   ACCEPTED  one reading edited after signing: chain breaks
     shp_<tag>_forged   ACCEPTED  handover scan with a reused photo and a moved time

   Staged shipments go through the real money path (terms frozen and hashed, Stripe quote
   finalised, importer accepts the exact hash). The importer then pays each deposit with the
   3-D Secure test card from the shipment page; the replay itself is run during the demo.
3. Only then archives every earlier demo shipment (never deletes: evidence, ledger entries and
   Stripe objects stay intact and reachable; they only leave the lists).
"""

import argparse
import sys

from app import audit
from app.billing import money_path
from app.billing.stripe_client import client_for_exporter
from app.demo.replay import new_demo_shipment
from app.rules import terms as T

STAGED = ("a_backup", "b", "tamper", "forged")


def is_staged_replay(sid: str) -> bool:
    """A staged shipment kept for a replay (its replay brings its own logger)."""
    import re
    return re.fullmatch(r"shp_[a-z0-9]+_(" + "|".join(STAGED) + ")", sid or "") is not None


def live_twin(sid: str) -> str | None:
    """The same run's live shipment (shp_<tag>_a) for a staged replay shipment, else None."""
    import re
    m = re.fullmatch(r"(shp_[a-z0-9]+)_(" + "|".join(STAGED) + ")", sid or "")
    return f"{m.group(1)}_a" if m else None
SCENARIO = {"a": "case_a", "a_backup": "case_a", "b": "case_b", "tamper": "tampered",
            "forged": "forged_handover"}


def _user(conn, party: str, org_id: str) -> dict:
    return conn.execute("SELECT * FROM users WHERE party = %s AND org_id = %s ORDER BY id"
                        " LIMIT 1", (party, org_id)).fetchone()


def archive_old(conn, actor: str, keep: list[str] = ()) -> list[str]:
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM shipments WHERE is_demo AND archived_at IS NULL ORDER BY created_at")
        if r["id"] not in keep]
    with conn.transaction():
        for sid in ids:
            conn.execute("UPDATE shipments SET archived_at = now() WHERE id = %s", (sid,))
            audit.append(conn, actor, "shipment.archived", {"id": sid, "reason": "new demo run"},
                         shipment_id=sid)
    conn.commit()
    return ids


def to_accepted(conn, sid: str) -> None:
    """Standard terms -> Stripe quote -> importer accepts the exact hash (real money path)."""
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    exp, imp = _user(conn, "exporter", s["exporter_id"]), _user(conn, "importer", s["importer_id"])
    client = client_for_exporter(conn, s["exporter_id"])
    h = money_path.freeze_terms(conn, sid, T.worked_example(), exp["id"])["canonical_hash"]
    conn.commit()
    money_path.create_quote(conn, client, sid, exp["id"])
    conn.commit()
    money_path.accept(conn, client, sid, imp["id"], h)
    conn.commit()


def stage(conn, tag: str, *, keep_old: bool = False) -> dict:
    admin = conn.execute("SELECT * FROM users WHERE party = 'admin' ORDER BY id LIMIT 1"
                         ).fetchone()
    actor = f"user:{admin['id']}"
    for k in ("a",) + STAGED:
        if conn.execute("SELECT 1 FROM shipments WHERE id = %s", (f"shp_{tag}_{k}",)).fetchone():
            raise SystemExit(f"tag {tag!r} is already used; pick another with --tag")
    # Stripe must answer before anything changes: a broken key on demo morning must not
    # leave the old (paid) run archived and the new one half built.
    tpl = conn.execute("SELECT exporter_id FROM shipments WHERE id = 'shp_demo'").fetchone()
    client_for_exporter(conn, tpl["exporter_id"]).v1.quotes.list(params={"limit": 1})
    made = []
    for k in ("a",) + STAGED:
        sid = f"shp_{tag}_{k}"
        new_demo_shipment(conn, sid, actor=actor)
        if k in STAGED:
            to_accepted(conn, sid)
        made.append(sid)
    # Only now, with the whole new run in place, do earlier runs leave the lists. If anything
    # above failed, the old run is untouched; run stage again (a new tag) to start over.
    archived = [] if keep_old else archive_old(conn, actor, keep=made)
    return {"archived": archived, "created": made}


def next_tag(conn) -> str:
    i = 1
    while conn.execute("SELECT 1 FROM shipments WHERE id LIKE %s", (f"shp_run{i}\\_%",)
                       ).fetchone():
        i += 1
    return f"run{i}"


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv
    load_dotenv()
    from app import db
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tag", help="short name for this run, e.g. run2 (default: next free)")
    ap.add_argument("--keep-old", action="store_true", help="do not archive earlier runs")
    a = ap.parse_args(argv)
    with db.connect() as conn:
        tag = a.tag or next_tag(conn)
        r = stage(conn, tag, keep_old=a.keep_old)
        print(f"Archived {len(r['archived'])} earlier demo shipment(s).")
        for sid in r["created"]:
            st = conn.execute("SELECT state FROM shipments WHERE id = %s", (sid,)).fetchone()
            k = sid.split(f"shp_{tag}_", 1)[1]
            print(f"  {sid:24} {st['state']:10} replay: {SCENARIO[k]}")
        print("\nNext: sign in as the importer and pay each ACCEPTED deposit (card 4000 0027 6000 "
              "3184, any future date, any CVC, complete 3-D Secure). Then run the preflight:\n"
              "  uv run python -m app.demo.preflight")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
