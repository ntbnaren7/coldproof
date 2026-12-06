"""Pre-demo checks (step 13).  uv run python -m app.demo.preflight

Run before every rehearsal and before the real demo. Prints PASS / WARN / FAIL per check and
exits 1 if anything would break a demo step. Read-only: it changes nothing (no secrets are
printed; the AI key is checked for shape only, so it costs nothing).
"""

import os
import sys
from collections.abc import Callable

Result = tuple[str, str]           # (PASS | WARN | FAIL, message)


def _db(conn) -> Result:
    from app.db import MIGRATIONS_DIR
    files = {p.name for p in MIGRATIONS_DIR.glob("*.sql")}
    done = {r["filename"] for r in conn.execute("SELECT filename FROM schema_migrations")}
    missing = sorted(files - done)
    return ("FAIL", "migrations not applied: " + ", ".join(missing) +
            " (uv run python -m app.db migrate)") if missing else \
        ("PASS", f"database reachable, all {len(files)} migrations applied")


def _ledger(conn) -> Result:
    from app import audit
    c = audit.verify_chain(conn)
    return ("PASS", f"audit ledger hash chain intact ({c.entries} entries)") if c.ok else \
        ("FAIL", f"audit ledger broken at entry {c.bad_seq}: {c.reason}")


def _demo_mode(conn) -> Result:
    from app.config import settings
    return ("PASS", "DEMO_MODE on (replays and 'end review window now' available)") \
        if settings.demo_mode else ("FAIL", "DEMO_MODE is off: replays are refused")


def _tunnel(conn) -> Result:
    url = os.environ.get("APP_BASE_URL", "")
    if url.startswith(("http://localhost", "http://127.0.0.1")):
        return ("WARN", f"APP_BASE_URL is local ({url}): everything works on this machine; phone "
                "scans and links opened on other devices need a public https address")
    if not url.startswith("https://"):
        return ("FAIL", f"APP_BASE_URL must be http://localhost:8000 or a public https address "
                f"(now {url or 'unset'}): Stripe redirects and the invoice evidence link use it")
    try:                       # httpx: some proxies' bot checks reject urllib's client
        import httpx
        ok = httpx.get(url.rstrip("/") + "/healthz", timeout=10).status_code == 200
    except Exception as e:
        return ("FAIL", f"public address not reachable at {url} ({type(e).__name__}); "
                "check it or set APP_BASE_URL=http://localhost:8000")
    return ("PASS", f"public address reachable: {url}") if ok else ("FAIL", f"{url}/healthz not 200")


def _exporter_stripe(conn) -> Result:
    from app.billing.stripe_client import client_for_exporter
    exp = conn.execute("SELECT id FROM exporters ORDER BY id LIMIT 1").fetchone()
    try:
        client_for_exporter(conn, exp["id"]).v1.quotes.list(params={"limit": 1})
    except Exception as e:
        return ("FAIL", f"exporter Stripe key does not work ({type(e).__name__})")
    return ("PASS", "exporter Stripe sandbox reachable (quotes, deposits, invoices)")


def _platform(conn) -> Result:
    from app.billing import platform
    from app.billing.stripe_client import platform_client
    exp = conn.execute("SELECT id FROM exporters ORDER BY id LIMIT 1").fetchone()
    try:
        b = platform.bill(conn, platform_client(), exp["id"])
    except Exception as e:
        return ("FAIL", f"platform Stripe key does not work ({type(e).__name__})")
    if b["error"]:
        return ("FAIL", f"our own billing: {b['error']} (uv run python -m app.billing.platform)")
    st = b["stripe"]
    off = [k for k, n in st["counts"].items() if n != st["ours"].get(k)]
    if off:
        return ("WARN", "Stripe's preview and ColdProof's records differ for: " + ", ".join(off)
                + " (see /billing)")
    if b["unsent"]:
        return ("WARN", f"{b['unsent']} billable event(s) not yet sent to Stripe "
                "(POST /admin/meters/send or wait for the retry)")
    return ("PASS", f"our billing ready: next invoice preview "
            f"{b['stripe']['total'] / 100:,.2f} {b['stripe']['currency'].upper()}")


def _webhooks(conn) -> Result:
    row = conn.execute("SELECT max(processed_at) AS at FROM stripe_events WHERE account ="
                       " 'exporter' AND processed_at > now() - interval '24 hours'").fetchone()
    if row["at"] is None:
        return ("WARN", "no Stripe webhook processed in 24 h: make sure `stripe listen ... "
                "--forward-to localhost:8000/webhooks/stripe/exporter` is running, or the "
                "deposit will not move the shipment to Deposit paid")
    return ("PASS", f"Stripe webhooks arriving (last {row['at']:%H:%M} UTC)")


def _ai(conn) -> Result:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key.startswith("sk-ant-") or len(key) < 40:
        return ("WARN", "no ANTHROPIC_API_KEY: the terms drafter shows 'unavailable, fill by "
                "hand', the explanation shows the facts sheet and claims use the plain letter. "
                "Demo step 1 (AI draft ignoring the injected instruction) needs a key")
    from app.ai import gateway
    return ("PASS", "ANTHROPIC_API_KEY present (shape only; not called); models: " +
            ", ".join(f"{p} {gateway.model(p)}" for p in gateway.MODELS))


def _users(conn) -> Result:
    from app import auth
    pw = os.environ.get("DEMO_USER_PASSWORD", "")
    bad = [r["email"] for r in conn.execute(
        "SELECT email, password_hash FROM users WHERE party IN ('exporter', 'importer',"
        " 'forwarder', 'admin') ORDER BY party")
        if not auth.check_password(pw, r["password_hash"])]
    return ("FAIL", "demo password does not work for: " + ", ".join(bad)) if bad else \
        ("PASS", "all demo accounts sign in with DEMO_USER_PASSWORD")


RUN = {"a": "DRAFT", "a_backup": "DEPOSIT_PAID", "b": "DEPOSIT_PAID",
       "tamper": "DEPOSIT_PAID", "forged": "DEPOSIT_PAID"}


def _run(conn) -> Result:
    """The newest staged run must be complete (all five shipments) and each ready."""
    row = conn.execute("SELECT id FROM shipments WHERE is_demo AND archived_at IS NULL"
                       " AND id ~ '^shp_[a-z0-9]+_a$' AND EXISTS (SELECT 1 FROM shipments b"
                       " WHERE b.id = substring(shipments.id from 1 for length(shipments.id) - 1)"
                       " || 'tamper') ORDER BY created_at DESC LIMIT 1").fetchone()
    if row is None:
        return ("FAIL", "no complete staged run: uv run python -m app.demo.stage")
    tag = row["id"][4:-2]
    got = {r["id"]: r for r in conn.execute(
        "SELECT id, state, archived_at FROM shipments WHERE id = ANY(%s)",
        ([f"shp_{tag}_{k}" for k in RUN],))}
    problems, warns = [], []
    live = {r["shipment_id"] for r in conn.execute(
        "SELECT shipment_id FROM shipment_devices WHERE shipment_id = ANY(%s)",
        ([f"shp_{tag}_{k}" for k in RUN if k != "a"],))}
    for sid in sorted(live):
        problems.append(f"{sid} was used for live scans, so its replay will refuse "
                        "(stage again)")
    for k, want in RUN.items():
        r = got.get(f"shp_{tag}_{k}")
        if r is None or r["archived_at"] is not None:
            problems.append(f"shp_{tag}_{k} missing (stage again)")
        elif k == "a" and r["state"] != want:
            # the live Case A shipment was already used (e.g. a rehearsal): the replays still
            # work on the pre-paid ones, only the live upload/draft/quote steps need a new run
            warns.append(f"shp_{tag}_a is already {r['state']}: the live steps 1-2 need a "
                         "fresh run (uv run python -m app.demo.stage); start from _a_backup")
        elif r["state"] != want:
            hint = " (importer pays the deposit)" if r["state"] == "ACCEPTED" else \
                " (already used: stage again)"
            problems.append(f"shp_{tag}_{k} is {r['state']}, expected {want}{hint}")
    if problems:
        return ("FAIL", "; ".join(problems + warns))
    if warns:
        return ("WARN", "; ".join(warns))
    return ("PASS", f"run {tag} ready: " + ", ".join(f"{k} {RUN[k].lower()}" for k in RUN))


CHECKS: list[tuple[str, Callable]] = [
    ("Database", _db), ("Ledger", _ledger), ("Demo mode", _demo_mode), ("Address", _tunnel),
    ("Stripe (exporter)", _exporter_stripe), ("Stripe (ColdProof billing)", _platform),
    ("Webhooks", _webhooks), ("AI", _ai), ("Accounts", _users), ("Demo run", _run),
]


TIMEOUT_S = 25


def run(conn) -> list[tuple[str, str, str]]:
    """Each check in turn, none allowed to hang the preflight (network calls time out)."""
    import concurrent.futures as cf
    out = []
    pool = cf.ThreadPoolExecutor(max_workers=1)
    for name, fn in CHECKS:
        fut = pool.submit(fn, conn)
        try:
            level, msg = fut.result(timeout=TIMEOUT_S)
        except cf.TimeoutError:
            level, msg = "FAIL", f"no answer within {TIMEOUT_S} s (network?)"
            out.append((name, level, msg))
            break                              # the connection is busy; stop here
        except Exception as e:                 # a check that crashes is itself a failure
            level, msg = "FAIL", f"check crashed: {type(e).__name__}: {e}"
        out.append((name, level, msg))
        conn.rollback()
    pool.shutdown(wait=False)
    return out


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv()
    from app import db
    with db.connect() as conn:
        res = run(conn)
    for name, level, msg in res:
        print(f"{level:4}  {name:26} {msg}")
    fails = sum(r[1] == "FAIL" for r in res)
    print(f"\n{'READY' if not fails else 'NOT READY'}: {fails} fail, "
          f"{sum(r[1] == 'WARN' for r in res)} warn")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
