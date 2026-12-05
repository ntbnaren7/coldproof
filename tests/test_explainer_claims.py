"""Step 11: explainer (numbers check) + claims agent (pack PDF, letter, send, meter).

Acceptance (17A): an invented number is rejected and the facts sheet is shown; a claim send
moves the claim to SENT and writes exactly one `claim_packs_sent` meter row.
"""

import io

import psycopg
import pytest

from app.ai import explainer, gateway, numbers_check
from app.claims import agent
from evidence_kit import as_user
from test_drafter import FakeModel
from test_finalise import client, delivered, fake, lg  # noqa: F401 (fixtures)
from test_ingest import count


@pytest.fixture
def model(monkeypatch):
    holder = {}

    def use(*outputs):
        holder["m"] = FakeModel(*outputs)
        monkeypatch.setattr(gateway, "_client", lambda: holder["m"])
        return holder["m"]
    return use


def sheet_text(conn, sid="shp_demo"):
    return "\n".join(explainer.latest(conn, sid)["sheet"])


# --- numbers check (pure) ----------------------------------------------------------------------

SHEET = ("Exporter's leg: 03 Dec 2026 10:34 UTC to 03 Dec 2026 12:49 UTC. 95 min (1 h 35 min) "
         "counted outside the range; peak 6.3 °C; 199.5 degree-minutes.\n"
         "Spell 11:04 UTC to 12:39 UTC.\nTier 2: 8% = $640.00 off. Balance due $4,960.00.")


@pytest.mark.parametrize("text, ok", [
    ("The truck ran warm for 95 min, peaking at 6.3 °C.", True),
    ("That is 1 h 35 min above the range, 199.5 degree-minutes.", True),
    ("From 11:04 to 12:39 UTC on 03 Dec 2026.", True),
    ("So $640 comes off and $4,960 is due.", True),
    ("The peak was 6.4 °C.", False),                     # rounded / invented
    ("It lasted about 96 minutes.", False),
    ("The spell began at 11:05 UTC.", False),            # invented time
    ("Roughly 2 hours.", True),                          # 2 is on the sheet (tier 2)
    ("A refund of $700 is due.", False),
    ("It fell to -6.3 °C.", False),                     # sign flipped
    ("We claim forty thousand dollars.", False),         # money in words
    ("About ninety five minutes.", False),
    ("On 3 December 2026 at 11:04 UTC.", True),          # same date, other spelling
    ("On 04 Dec 2026.", False),                          # a date not on the sheet
])
def test_numbers_check(text, ok):
    assert (numbers_check.unknown(text, SHEET) == []) is ok


# --- explainer ----------------------------------------------------------------------------------

def good_explanation(conn):
    return {"legs": [
        {"leg": "exporter", "text": "On the truck to the airport the fish was outside the range "
                                    "for 95 min, peaking at 6.3 °C. The exporter bears this leg."},
        {"leg": "carrier", "text": "The air leg stayed within the agreed range."},
        {"leg": "importer", "text": "The last leg to the cold store stayed within range."}],
        "summary": "Tier 2 applies: $640.00 comes off, so the balance due is $4,960.00."}


def test_explanation_passes_and_is_shown(client, conn, fake, lg, model):
    delivered(client, conn, fake, lg, "case_a")
    m = model(good_explanation(conn))
    as_user(client, "usr_importer")
    r = client.post("/shipments/shp_demo/explain").json()
    assert r["status"] == "pass"
    req = m.requests[0]["messages"][0]["content"]
    assert req.startswith("<facts>") and "6.3 °C" in req and "$640.00" in req
    assert m.requests[0]["model"] == "claude-haiku-5-5"               # small job, small model
    assert m.requests[0]["output_config"]["effort"] == "low"
    html = client.get("/shipments/shp_demo").text
    assert "Numbers checked" in html and "peaking at 6.3 °C" in html
    assert client.post("/shipments/shp_demo/explain").json()["cached"] is True
    assert len(m.requests) == 1                                  # no second model call


def test_invented_number_falls_back_to_the_facts(client, conn, fake, lg, model):
    delivered(client, conn, fake, lg, "case_a")
    bad = good_explanation(conn)
    bad["summary"] = "About $700 comes off; the balance due is $4,900."
    model(bad)
    as_user(client, "usr_exporter")
    r = client.post("/shipments/shp_demo/explain").json()
    assert r["status"] == "fail" and "700" in r["failure"]
    html = client.get("/shipments/shp_demo").text
    assert "Numbers checked" not in html and "About $700" not in html
    assert "balance due $4,960.00" in html                        # the facts sheet instead
    row = conn.execute("SELECT numbers_check FROM explanations").fetchone()
    assert row["numbers_check"] == "fail"


def test_explainer_down_shows_the_facts(client, conn, fake, lg, model):
    delivered(client, conn, fake, lg, "case_a")
    model("refusal")
    as_user(client, "usr_importer")
    assert client.post("/shipments/shp_demo/explain").json()["status"] == "fail"
    assert "balance due $4,960.00" in client.get("/shipments/shp_demo").text


def test_missing_leg_or_long_text_fails(conn):
    s = SHEET
    assert explainer.check({"legs": [{"leg": "exporter", "text": "x"}], "summary": "y"}, s)
    long = {"legs": [{"leg": k, "text": "word " * 81} for k in explainer.LEG_TEXT],
            "summary": "ok"}
    assert "longer than" in explainer.check(long, s)


def test_outsiders_cannot_explain_or_read(client, conn, fake, lg, model):
    delivered(client, conn, fake, lg, "case_a")
    as_user(client, "usr_forwarder")
    assert client.post("/shipments/shp_demo/explain").status_code == 404
    assert client.get("/api/shipments/shp_demo/explanation").status_code == 404


# --- claims -------------------------------------------------------------------------------------

def claim_id(conn):
    return conn.execute("SELECT id FROM claims").fetchone()["id"]


def good_letter(conn):
    c, s, adj = agent._load(conn, claim_id(conn))
    lines = agent.sheet(conn, c, s, adj)
    leg = next(x for x in lines if x.startswith("Air leg"))
    return {"narrative": "The signed log shows the cargo outside the agreed range on the air "
                         "leg: " + leg,
            "letter": {"to": "Emirates, Cargo Claims",
                       "subject": f"Notice of claim, air waybill {c['awb_number']}",
                       "body": f"Dear Sir or Madam,\n\nWe give notice of a claim. {leg}\n\n"
                               "Amount claimed: [AMOUNT].\n\nThe evidence pack is attached. "
                               "Please acknowledge receipt.\n\nYours faithfully"}}


def case_b(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_b")
    assert count(conn, "claims", "status = 'OPEN' AND bearer = 'importer'") == 1
    # the test kit back-dates scans by about a month; open the 14-day window from today
    conn.execute("UPDATE claims SET deadline_at = now() + interval '10 days'")
    conn.commit()
    return claim_id(conn)


def test_claim_pack_and_ai_letter(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    m = model(good_letter(conn))
    as_user(client, "usr_importer")
    r = client.post(f"/claims/{cid}/draft").json()
    assert r["status"] == "DRAFTED" and r["letter_source"] == "ai"
    assert m.requests[0]["model"] == "claude-haiku-5-5"
    from app.ai import usage
    s = usage.summary(conn)                       # what the AI cost, from the logged tokens
    j = s["by_job"][("claim_letter", "claude-haiku-5-5")]
    assert j["calls"] == 1 and j["usd"] == pytest.approx((1200 * 0.10 + 800 * 0.50) / 1e6)
    assert s["by_shipment"]["shp_demo"] == pytest.approx(j["usd"])
    pdf = client.get(f"/claims/{cid}/pack.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    import hashlib
    assert hashlib.sha256(pdf.content).hexdigest() == r["pack_sha256"] == \
        pdf.headers["x-content-sha256"]
    from pypdf import PdfReader
    text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.content)).pages)
    assert "evidence pack" in text and "How to verify the signatures" in text
    assert "BEGIN PUBLIC KEY" in text and "Signed logger records" in text
    html = client.get("/shipments/shp_demo").text
    assert "Letter drafted by AI, numbers checked" in html and "[AMOUNT]" in html


@pytest.mark.parametrize("mutate, why", [
    (lambda L: L["letter"].update(body=L["letter"]["body"].replace("[AMOUNT]", "$5,000")),
     "placeholder"),
    (lambda L: L["letter"].update(body=L["letter"]["body"] + " Loss of USD 900."), "money"),
    (lambda L: L.update(narrative=L["narrative"] + " It peaked at 9.9 °C."), "numbers"),
])
def test_bad_ai_letter_falls_back_to_the_plain_letter(client, conn, fake, lg, model, mutate, why):
    cid = case_b(client, conn, fake, lg)
    L = good_letter(conn)
    mutate(L)
    model(L)
    as_user(client, "usr_importer")
    r = client.post(f"/claims/{cid}/draft").json()
    assert r["letter_source"] == "template" and why in r["ai_failure"]
    assert r["ai_unavailable"] is False                 # the AI answered; its letter failed
    d = conn.execute("SELECT letter_draft FROM claims").fetchone()["letter_draft"]
    assert "[AMOUNT]" in d["letter"]["body"] and "$" not in d["letter"]["body"]


def test_only_the_bearer_prepares_downloads_and_sends(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    for who in ("usr_exporter", "usr_forwarder"):
        as_user(client, who)
        assert client.post(f"/claims/{cid}/draft").status_code == 403
    model(good_letter(conn))
    as_user(client, "usr_admin")                                # admin may prepare
    assert client.post(f"/claims/{cid}/draft").status_code == 200
    as_user(client, "usr_exporter")
    assert client.get(f"/claims/{cid}/pack.pdf").status_code == 404
    assert "Open evidence pack" not in client.get("/shipments/shp_demo").text
    for who in ("usr_exporter", "usr_admin"):
        as_user(client, who)
        assert client.post(f"/claims/{cid}/send", json={
            "to_email": "claims@airline.test", "subject": "Notice of claim",
            "body": "Amount claimed: USD 1,000. Evidence attached."}).status_code == 403


def test_send_moves_to_sent_and_meters_once(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    model(good_letter(conn))
    as_user(client, "usr_importer")
    client.post(f"/claims/{cid}/draft")
    body = {"to_email": "claims@airline.test", "subject": "Notice of claim, AWB",
            "body": "Dear Sir or Madam, amount claimed: [AMOUNT]. Evidence attached."}
    r = client.post(f"/claims/{cid}/send", json=body)
    assert r.status_code == 422 and "[AMOUNT]" in r.json()["detail"]
    assert client.post(f"/claims/{cid}/send", json={**body, "to_email": "not-an-email",
                       "body": "Amount claimed: USD 1,200. Evidence attached."}).status_code \
        in (422,)
    ok = {**body, "body": "Dear Sir or Madam, amount claimed: USD 1,200. Evidence attached."}
    r = client.post(f"/claims/{cid}/send", json=ok)
    assert r.status_code == 200 and r.json()["status"] == "SENT"
    c = conn.execute("SELECT * FROM claims").fetchone()
    assert c["status"] == "SENT" and c["sent_to"] == "claims@airline.test"
    assert c["letter_sent"]["edited"] is True
    assert count(conn, "meter_events", f"identifier = 'claim_packs_sent:{cid}'") == 1
    assert count(conn, "outbox", "kind = 'claim' AND to_email = 'claims@airline.test'") == 1
    assert client.post(f"/claims/{cid}/send", json=ok).status_code == 409     # once
    assert count(conn, "meter_events", "meter = 'claim_packs_sent'") == 1
    trig = [r["payload_json"].get("trigger") for r in conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'claim.transition' ORDER BY seq")]
    assert trig == ["draft", "send"]
    html = client.get("/shipments/shp_demo").text            # the sender sees what went out
    assert "The e-mail as sent (edited from the draft)" in html
    assert "amount claimed: USD 1,200" in html and "claims@airline.test" in html


def test_send_before_the_pack_is_refused(client, conn, fake, lg):
    cid = case_b(client, conn, fake, lg)
    as_user(client, "usr_importer")
    r = client.post(f"/claims/{cid}/send", json={
        "to_email": "claims@airline.test", "subject": "Notice of claim",
        "body": "Amount claimed: USD 1,200. Evidence attached."})
    assert r.status_code == 409 and "prepare the pack first" in r.json()["detail"]


def test_past_deadline_expires_and_blocks(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    conn.execute("UPDATE claims SET deadline_at = now() - interval '1 minute'")
    conn.commit()
    as_user(client, "usr_importer")
    assert client.post(f"/claims/{cid}/draft").status_code == 409
    as_user(client, "usr_admin")
    assert client.post("/admin/claims/expire-due").json()["expired"] == [cid]
    assert conn.execute("SELECT status FROM claims").fetchone()["status"] == "EXPIRED"


def test_model_down_still_gives_a_pack_and_plain_letter(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    model("refusal")
    as_user(client, "usr_importer")
    r = client.post(f"/ui/claims/{cid}/draft", follow_redirects=False)
    from urllib.parse import unquote
    # the notice says what happened (found in the dry run: it blamed a letter that never existed)
    assert "AI was unavailable" in unquote(r.headers["location"])
    d = conn.execute("SELECT status, letter_draft FROM claims").fetchone()
    assert d["status"] == "DRAFTED" and d["letter_draft"]["source"] == "template"


def test_ui_claim_flow(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    model(good_letter(conn))
    as_user(client, "usr_importer")
    assert "Prepare the claim pack" in client.get("/shipments/shp_demo").text
    r = client.post(f"/ui/claims/{cid}/draft", follow_redirects=False)
    assert "ok=" in r.headers["location"]
    r = client.post(f"/ui/claims/{cid}/send", data={
        "to_email": "claims@airline.test", "subject": "Notice of claim",
        "body": "Dear Sir or Madam, amount claimed: USD 1,200. Evidence attached."},
        follow_redirects=False)
    assert "ok=" in r.headers["location"], r.headers["location"]
    assert "Sent to <b>claims@airline.test</b>" in client.get("/shipments/shp_demo").text


def test_claim_tables_append_only(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    model(good_letter(conn), good_explanation(conn))
    as_user(client, "usr_importer")
    client.post(f"/claims/{cid}/draft")
    for sql in ("UPDATE claim_packs SET sha256 = repeat('0', 64)",
                "DELETE FROM claim_packs"):
        with pytest.raises(psycopg.errors.Error):
            conn.execute(sql)
        conn.rollback()


def test_digits_inside_identifiers_do_not_widen_the_allowed_numbers():
    sheet = "Air waybill 176-12345675; verification ver_3f9a07b2; fingerprint d66c736ed829108b."
    assert numbers_check.unknown("AWB 176-12345675, fingerprint d66c736ed829108b", sheet) == []
    assert numbers_check.unknown("It lasted 7 hours", sheet) == ["7"]
    assert numbers_check.unknown("AWB 176-12345676", sheet)          # another AWB


def test_prepare_and_send_are_in_the_ledger_and_frozen(client, conn, fake, lg, model):
    cid = case_b(client, conn, fake, lg)
    model(good_letter(conn))
    as_user(client, "usr_importer")
    sha = client.post(f"/claims/{cid}/draft").json()["pack_sha256"]
    client.post(f"/claims/{cid}/send", json={
        "to_email": "claims@airline.test", "subject": "Notice of claim\r\nBcc: x@evil.test",
        "body": "Dear Sir or Madam, amount claimed: USD 1,200. Evidence attached."})
    led = {r["action"]: r["payload_json"] for r in conn.execute(
        "SELECT action, payload_json FROM audit_log WHERE action IN ('claim.prepared',"
        " 'claim.sent')")}
    assert led["claim.prepared"]["pack_sha256"] == sha == led["claim.sent"]["pack_sha256"]
    assert led["claim.sent"]["to_email"] == "claims@airline.test"
    assert "\n" not in conn.execute("SELECT letter_sent FROM claims").fetchone()[
        "letter_sent"]["subject"]
    for sql in ("UPDATE claims SET pack_sha256 = repeat('0', 64)",
                "UPDATE claims SET sent_to = 'other@x.test'",
                "DELETE FROM claims"):
        with pytest.raises(psycopg.errors.Error):
            conn.execute(sql)
        conn.rollback()


def test_lapsed_claim_shows_no_actions(client, conn, fake, lg):
    cid = case_b(client, conn, fake, lg)
    conn.execute("UPDATE claims SET deadline_at = now() - interval '1 minute'")
    conn.commit()
    as_user(client, "usr_importer")
    html = client.get("/shipments/shp_demo").text
    assert "Deadline passed" in html and "Prepare the claim pack" not in html
    assert cid


def test_facts_sheet_says_balance_is_before_later_agreed_changes(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    assert "before any change both parties agree later" in sheet_text(conn)


def test_a_faithful_copy_of_the_sheet_passes_the_numbers_check(client, conn, fake, lg):
    """Found in the first live run (2026-12-05): the sheet said "the two parties", the model
    copied it, and the check (rightly strict on numbers in words) failed every explanation."""
    delivered(client, conn, fake, lg, "case_a")
    text = sheet_text(conn)
    assert numbers_check.unknown(text, text) == []     # the sheet passes its own check
