"""Live phone scans in the demo: the exporter starts the script logger from the shipment page.

Found live (2026-12-05): a dispatch scan on a staged shipment failed with "no logger paired",
because only replays set up the simulated logger."""

import dataclasses

from app.web import routes as web_routes
from evidence_kit import as_user
from test_replay import admin, client, fake, to_deposit_paid  # noqa: F401 (fixtures)


def demo_pages(monkeypatch):
    monkeypatch.setattr(web_routes, "settings",
                        dataclasses.replace(web_routes.settings, demo_mode=True))


def test_exporter_starts_the_logger_then_a_live_code_is_signed(client, conn, fake, monkeypatch):
    demo_pages(monkeypatch)
    to_deposit_paid(client, conn, fake)
    as_user(client, "usr_exporter")
    page = client.get("/shipments/shp_demo").text
    assert "Start the demo logger" in page and "Open scanner" not in page
    r = client.post("/ui/shipments/shp_demo/demo-logger", follow_redirects=False)
    assert r.status_code == 303 and "is recording and paired" in r.headers["location"].replace("%20", " ")
    dev = conn.execute("SELECT device_id, position FROM shipment_devices WHERE shipment_id ="
                       " 'shp_demo'").fetchone()
    assert dev["device_id"] == "lgr-live-shp_demo" and dev["position"] == "core"
    act = conn.execute("SELECT actor, payload_json FROM audit_log WHERE action ="
                       " 'logger.demo_started'").fetchone()
    assert act["actor"] == "user:usr_exporter" and act["payload_json"]["simulated"] is True
    page = client.get("/shipments/shp_demo").text
    assert "Start the demo logger" not in page and "Open scanner" in page
    code = client.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                                 "kind": "dispatch"}).json()["code"]
    env = client.post("/logger-sim/sign-challenge", json={"shipment_id": "shp_demo",
                                                         "code": code}).json()
    assert env["record"]["type"] == "checkpoint" and env["record"]["challenge_code"] == code
    assert env["record"]["device_id"] == "lgr-live-shp_demo"
    # starting it again changes nothing
    client.post("/ui/shipments/shp_demo/demo-logger")
    assert conn.execute("SELECT count(*) n FROM shipment_devices WHERE shipment_id ="
                        " 'shp_demo'").fetchone()["n"] == 1


def test_only_the_exporter_or_admin_starts_it(client, conn, fake, monkeypatch):
    demo_pages(monkeypatch)
    to_deposit_paid(client, conn, fake)
    for who in ("usr_importer", "usr_forwarder"):
        as_user(client, who)
        assert "Start the demo logger" not in client.get("/shipments/shp_demo").text
        r = client.post("/ui/shipments/shp_demo/demo-logger", follow_redirects=False)
        assert "only the shipment" in r.headers["location"].replace("%20", " ") or \
            "only the shipment%E2%80%99s" in r.headers["location"]
    assert conn.execute("SELECT count(*) n FROM shipment_devices").fetchone()["n"] == 0
    as_user(client, "usr_admin")
    r = client.post("/ui/shipments/shp_demo/demo-logger", follow_redirects=False)
    assert "is recording and paired" in r.headers["location"].replace("%20", " ")


def test_a_live_logger_and_a_replay_never_mix(client, conn, fake, monkeypatch):
    demo_pages(monkeypatch)
    to_deposit_paid(client, conn, fake)
    as_user(client, "usr_exporter")
    client.post("/ui/shipments/shp_demo/demo-logger")
    as_user(client, "usr_admin")
    r = client.post("/ui/shipments/shp_demo/replay", data={"scenario": "case_a"},
                    follow_redirects=False)
    loc = r.headers["location"].replace("%20", " ")
    assert "Replay refused" in loc and ("already has logger readings" in loc
                                        or "another logger is already paired" in loc)


def test_off_outside_demo_mode(client, conn, fake, monkeypatch):
    from app.scans import service
    monkeypatch.setattr(service, "settings", dataclasses.replace(service.settings, demo_mode=False))
    to_deposit_paid(client, conn, fake)
    as_user(client, "usr_exporter")
    r = client.post("/ui/shipments/shp_demo/demo-logger", follow_redirects=False)
    assert "DEMO_MODE" in r.headers["location"]
    assert "Start the demo logger" not in client.get("/shipments/shp_demo").text


def test_staged_replay_shipments_keep_their_replay(conn):
    from app.demo.stage import is_staged_replay
    assert all(is_staged_replay(f"shp_run2_{k}") for k in ("a_backup", "b", "tamper", "forged"))
    assert not is_staged_replay("shp_run2_a") and not is_staged_replay("shp_demo")
    assert not is_staged_replay("shp_3f9a0c1d2e4b5a69")      # a shipment from the New button


def test_staged_shipment_points_to_its_live_twin():
    from app.demo.stage import live_twin
    assert live_twin("shp_run2_b") == live_twin("shp_run2_forged") == "shp_run2_a"
    assert live_twin("shp_run2_a") is None and live_twin("shp_demo") is None


def test_a_staged_shipment_can_go_live_and_preflight_then_says_so(conn, fake, monkeypatch):
    """Asked for live (2026-12-05): live scans on a staged shipment, with a clear warning."""
    from app.demo import preflight, stage
    from app.scans import service
    monkeypatch.setattr(stage, "client_for_exporter", lambda conn, eid: fake)
    stage.stage(conn, "t5")
    conn.execute("UPDATE shipments SET state = 'DEPOSIT_PAID' WHERE id LIKE 'shp_t5_%'"
                 " AND id <> 'shp_t5_a'")
    conn.commit()
    assert preflight._run(conn)[0] == "PASS"
    exporter = conn.execute("SELECT * FROM users WHERE id = 'usr_exporter'").fetchone()
    assert service.start_demo_logger(conn, exporter, "shp_t5_b")["device_id"] == "lgr-live-shp_t5_b"
    level, msg = preflight._run(conn)
    assert level == "FAIL" and "shp_t5_b was used for live scans" in msg


def test_live_logger_keeps_recording_and_uploads_without_gaps(client, conn, fake, monkeypatch):
    """Found live (2026-12-05): a live trip showed "no readings" and chain gaps, because the
    demo logger's readings stayed on the server machine."""
    import time as _time
    from app.scans import service
    demo_pages(monkeypatch)
    to_deposit_paid(client, conn, fake)
    as_user(client, "usr_exporter")
    t0 = int(_time.time())
    client.post("/ui/shipments/shp_demo/demo-logger")
    rows = lambda: conn.execute("SELECT seq, type, temp_mc FROM readings WHERE shipment_id ="  # noqa: E731
                                " 'shp_demo' ORDER BY seq").fetchall()
    assert [r["seq"] for r in rows()] == [0]                        # uploaded from seq 0
    monkeypatch.setattr(service.time, "time", lambda: t0 + 16 * 60)  # 16 minutes later
    code = client.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                                 "kind": "dispatch"}).json()["code"]
    env = client.post("/logger-sim/sign-challenge", json={"shipment_id": "shp_demo",
                                                         "code": code}).json()
    got = rows()
    assert [r["seq"] for r in got] == list(range(len(got)))         # no holes
    assert len(got) >= 4 and env["record"]["seq"] == len(got)        # 5-minute readings, then the code
    temps = {r["temp_mc"] for r in got}
    assert len(temps) > 1 and all(0 <= t <= 4000 for t in temps)     # in range, never flat


def test_a_short_live_trip_still_has_readings_at_each_scan(client, conn, fake, monkeypatch):
    """Found live (2026-12-05): a 3-minute live trip had no reading between dispatch and
    delivery, because the logger only recorded every 5 minutes."""
    import time as _time
    from app.scans import service
    demo_pages(monkeypatch)
    to_deposit_paid(client, conn, fake)
    as_user(client, "usr_exporter")
    t0 = int(_time.time())
    client.post("/ui/shipments/shp_demo/demo-logger")
    monkeypatch.setattr(service.time, "time", lambda: t0 + 60)          # one minute later
    code = client.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                                 "kind": "dispatch"}).json()["code"]
    env = client.post("/logger-sim/sign-challenge", json={"shipment_id": "shp_demo",
                                                         "code": code}).json()
    last = conn.execute("SELECT ts, type FROM readings WHERE shipment_id = 'shp_demo'"
                        " ORDER BY seq DESC LIMIT 1").fetchone()
    assert last["type"] == "reading" and last["ts"] == t0 + 60 == env["record"]["ts"]
