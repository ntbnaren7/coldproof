"""Script logger CLI (HANDOFF 17 step 2).

    uv run python -m logger_sim.logger init --device lg-0007
    uv run python -m logger_sim.logger start --device lg-0007 --shipment shp_demo
    uv run python -m logger_sim.logger read --device lg-0007 --shipment shp_demo --temp-mc 2600
    uv run python -m logger_sim.logger sign-challenge --device lg-0007 --shipment shp_demo --code K7Q2
    uv run python -m logger_sim.logger verify --device lg-0007 --shipment shp_demo
    uv run python -m logger_sim.logger scenario logger_sim/scenarios/case_a.yaml [--end-at now]
    uv run python -m logger_sim.logger register --device lg-0007 --url http://localhost:8000
    uv run python -m logger_sim.logger upload --device lg-0007 --shipment shp_demo --url http://localhost:8000
    uv run python -m logger_sim.logger tamper --device lg-0007 --shipment shp_demo --seq 12 --temp-mc 3000

Timestamps default to the current Unix time; pass --ts to set the logger's clock explicitly.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

from logger_sim import scenario as scenario_mod
from logger_sim.device import Logger, LoggerError


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True))


def cmd_init(a) -> int:
    pub = Logger(a.device).init(force=a.force)
    print(pub, end="")
    return 0


def cmd_start(a) -> int:
    p = Logger(a.device).start(a.shipment, force=a.force)
    print(f"started {a.shipment} on {a.device}: {p}")
    return 0


def cmd_read(a) -> int:
    env = Logger(a.device).read(a.shipment, a.temp_mc, a.ts if a.ts is not None else int(time.time()))
    _out({"seq": env["record"]["seq"], "hash": env["hash"]})
    return 0


def cmd_sign_challenge(a) -> int:
    env = Logger(a.device).sign_challenge(a.shipment, a.code, a.ts if a.ts is not None else int(time.time()))
    r = env["record"]
    _out({"seq": r["seq"], "ts": r["ts"], "hash": env["hash"], "sig": env["sig"],
          "record": r})
    return 0


def cmd_verify(a) -> int:
    res = Logger(a.device).verify(a.shipment)
    if res.ok:
        print(f"OK: {res.records} records, head {res.head}")
        return 0
    print(f"FAIL: {len(res.problems)} problem(s) in {res.records} records")
    for p in res.problems[:50]:
        print(f"  seq {p.seq}: {p.code}: {p.detail}")
    return 1


def cmd_scenario(a) -> int:
    sc = scenario_mod.load(a.file)
    if a.end_at:
        when = int(time.time()) if a.end_at == "now" else scenario_mod.ts_of(a.end_at)
        sc = scenario_mod.end_at(sc, when)
    lg = Logger(a.device or sc["device_id"])
    if not lg.key_path.exists():
        lg.init()
    envs = scenario_mod.run(sc, lg)
    res = lg.verify(sc["shipment_id"])
    print(f"{sc['name']}: {len(envs)} records -> {lg.chain_path(sc['shipment_id'])}")
    print(f"offline verification: {'OK' if res.ok else 'FAIL (' + ', '.join(sorted(res.codes())) + ')'}")
    return 0


def _post(url: str, payload: dict, password: str | None = None) -> int:
    headers = {"Content-Type": "application/json"}
    if password:
        headers["Authorization"] = "Basic " + base64.b64encode(f"cli:{password}".encode()).decode()
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print(r.read().decode())
            return 0
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode()[:2000]}", file=sys.stderr)
        return 1


def _admin_session(base: str, hdr: dict, email: str, password: str):
    """Sign in as the admin; returns an opener carrying the session cookie, or None."""
    import http.cookiejar
    import urllib.parse
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    form = urllib.parse.urlencode({"email": email, "password": password,
                                   "next": "/scan"}).encode()
    try:
        opener.open(urllib.request.Request(base + "/login", data=form, headers=hdr), timeout=30)
    except urllib.error.HTTPError as e:
        print(f"sign-in failed: HTTP {e.code}", file=sys.stderr)
        return None
    if not any(c.name == "cp_session" for c in jar):
        print("sign-in failed: wrong admin email or password", file=sys.stderr)
        return None
    return opener


def cmd_register(a) -> int:
    """Register the PUBLIC key with the server (POST /devices, admin only). The private key
    never leaves. Signs in as the admin first (session cookie), behind the portal password."""
    lg = Logger(a.device)
    base = a.url.rstrip("/")
    gate = a.password or os.environ.get("DASHBOARD_PASSWORD")
    admin_pw = a.admin_password or os.environ.get("DEMO_USER_PASSWORD", "")
    hdr = {"Authorization": "Basic " + base64.b64encode(f"cli:{gate}".encode()).decode()} \
        if gate else {}
    opener = _admin_session(base, hdr, a.admin_email, admin_pw)
    if opener is None:
        return 1
    req = urllib.request.Request(base + "/devices", method="POST", headers={
        **hdr, "Content-Type": "application/json"}, data=json.dumps(
        {"device_id": a.device, "public_key_pem": lg.public_key()}).encode())
    try:
        with opener.open(req, timeout=30) as r:
            print(r.read().decode())
            return 0
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode()[:2000]}", file=sys.stderr)
        return 1


def cmd_upload(a) -> int:
    lg = Logger(a.device)
    return _post(a.url.rstrip("/") + "/ingest/readings",
                 {"device_id": a.device, "shipment_id": a.shipment,
                  "envelopes": lg.envelopes(a.shipment)})


def cmd_tamper(a) -> int:
    """Demo only: edit one stored reading WITHOUT the key, to show the chain breaking."""
    lg = Logger(a.device)
    envs = lg.envelopes(a.shipment)
    hit = [e for e in envs if e["record"]["seq"] == a.seq]
    if not hit:
        raise LoggerError(f"no record with seq {a.seq}")
    hit[0]["record"]["temp_mC"] = a.temp_mc
    lg.overwrite_for_demo(a.shipment, envs)
    print(f"edited seq {a.seq} to {a.temp_mc} mC (signature not updated)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="logger", description="ColdProof script logger")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def dev(p, shipment=True):
        p.add_argument("--device", required=True)
        if shipment:
            p.add_argument("--shipment", required=True)

    p = sub.add_parser("init"); dev(p, False); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("start"); dev(p); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_start)
    p = sub.add_parser("read"); dev(p); p.add_argument("--temp-mc", type=int, required=True)
    p.add_argument("--ts", type=int); p.set_defaults(fn=cmd_read)
    p = sub.add_parser("sign-challenge"); dev(p); p.add_argument("--code", required=True)
    p.add_argument("--ts", type=int); p.set_defaults(fn=cmd_sign_challenge)
    p = sub.add_parser("verify"); dev(p); p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("scenario"); p.add_argument("file"); p.add_argument("--device")
    p.add_argument("--end-at", help="rebase the timeline so the logger stops at this time "
                   "(ISO 8601 or 'now'); the scenario files use fixed demo dates")
    p.set_defaults(fn=cmd_scenario)
    p = sub.add_parser("register"); dev(p, False); p.add_argument("--url", required=True)
    p.add_argument("--password", help="portal password (default: $DASHBOARD_PASSWORD)")
    p.add_argument("--admin-email", default="admin@demo.coldproof.test")
    p.add_argument("--admin-password", help="admin sign-in (default: $DEMO_USER_PASSWORD)")
    p.set_defaults(fn=cmd_register)
    p = sub.add_parser("upload"); dev(p); p.add_argument("--url", required=True)
    p.set_defaults(fn=cmd_upload)
    p = sub.add_parser("tamper"); dev(p); p.add_argument("--seq", type=int, required=True)
    p.add_argument("--temp-mc", type=int, required=True); p.set_defaults(fn=cmd_tamper)

    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except (LoggerError, scenario_mod.ScenarioError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
