"""Airline / insurer claim: evidence pack (code) + letter (AI, numbers-checked) + send (person).

OPEN --draft--> DRAFTED --send (a person, the bearer)--> SENT --> CLOSED; OPEN/DRAFTED -->
EXPIRED once the deadline passes unsent (HANDOFF 11.4, 13.2).

- The pack PDF is built by code from stored evidence only (signed log extract for the leg,
  scans with server times / GPS / photo hashes, airline status events, verifier verdict and
  guardrail results, device public key + how to re-verify, terms hash), kept byte for byte.
- The AI writes only {narrative, letter: {to, subject, body}} from a facts sheet with NO money
  on it. The amount claimed is left as the placeholder [AMOUNT] for the claimant; any number
  not on the sheet fails the numbers check and the code's template letter is used instead.
- A person (the party bearing the leg) reviews/edits and clicks Send: outbox mail, SENT,
  one `claim_packs_sent` meter row in the same transaction.
"""

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from psycopg.types.json import Jsonb

from app import audit
from app.ai import gateway, numbers_check
from app.ai.explainer import LEG_TEXT, _c, _dur, _hm, _t
from app.canonical import canonical_hash
from app.ids import new_id
from app.state_machine import claim_machine

PROMPT_VERSION = "claim-letter-1"
PLACEHOLDER = "[AMOUNT]"
EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")

SYSTEM = f"""You draft a cargo claim notice for a temperature excursion during air transport. \
You receive a facts sheet produced by code from a signed temperature log and airline records; \
it is the only source of truth.

Rules:
- Use only numbers, times, dates and identifiers printed on the facts sheet, written the same \
way, in digits. Do not compute, round or convert anything, and never write numbers or money \
in words.
- Never state a money amount. Where the amount claimed belongs, write exactly {PLACEHOLDER}; \
the claimant fills it in.
- narrative: at most 120 words, factual, what the log shows on the air leg.
- letter.to: the airline or insurer's cargo claims department by name (no e-mail address).
- letter.subject: one line naming the air waybill.
- letter.body: a formal notice of claim (at most 250 words) that says the evidence pack \
accompanies it, cites the facts, includes {PLACEHOLDER}, and asks for acknowledgement. Sign it as \
the claimant named on the sheet. No legal threats, no invented article numbers."""

SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["narrative", "letter"],
    "properties": {
        "narrative": {"type": "string"},
        "letter": {"type": "object", "additionalProperties": False,
                   "required": ["to", "subject", "body"],
                   "properties": {"to": {"type": "string"}, "subject": {"type": "string"},
                                  "body": {"type": "string"}}},
    },
}


class ClaimError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# --- facts --------------------------------------------------------------------------------------

def _load(conn, claim_id: str, lock: bool = False) -> tuple[dict, dict, dict]:
    c = conn.execute("SELECT * FROM claims WHERE id = %s" + (" FOR UPDATE" if lock else ""),
                     (claim_id,)).fetchone()
    if c is None:
        raise ClaimError(404, "claim not found")
    s = conn.execute(
        "SELECT s.*, e.name AS exporter_name, i.name AS importer_name, t.body_json AS terms,"
        " t.canonical_hash AS terms_hash FROM shipments s JOIN exporters e ON e.id ="
        " s.exporter_id JOIN importers i ON i.id = s.importer_id LEFT JOIN terms t"
        " ON t.id = s.terms_id WHERE s.id = %s", (c["shipment_id"],)).fetchone()
    adj = conn.execute("SELECT * FROM adjustments WHERE id = %s",
                       (c["adjustment_id"],)).fetchone()
    return c, s, adj


def _airline(conn, awb: str | None) -> str | None:
    if not awb:
        return None
    a = conn.execute("SELECT name FROM airlines WHERE awb_prefix = %s", (awb[:3],)).fetchone()
    return a["name"] if a else None


def _side(conn, user_id: str, s: dict) -> str | None:
    u = conn.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
    if u and u["party"] == "exporter" and u["org_id"] == s["exporter_id"]:
        return "exporter"
    if u and u["party"] == "importer" and u["org_id"] == s["importer_id"]:
        return "importer"
    if u and u["party"] == "admin":
        return "admin"
    return None


def sheet(conn, c: dict, s: dict, adj: dict) -> list[str]:
    """Claim facts sheet: no money on it (the claimant states the amount)."""
    facts = adj["explanation_facts_json"]
    leg = next(x for x in facts["legs"] if x["leg"] == c["leg"])
    terms = s["terms"]
    claimant = s["exporter_name"] if c["bearer"] == "exporter" else s["importer_name"]
    airline = _airline(conn, c["awb_number"])
    lines = [f"Claimant: {claimant} ({c['bearer']}). Claim against the {c['against']}"
             + (f" ({airline})" if airline and c["against"] == "airline" else "") + ".",
             f"Air waybill {c['awb_number'] or 'not recorded'}; shipment {s['id']}; route "
             f"{s['origin_iata'] or '?'} to {s['dest_iata'] or '?'}.",
             f"Agreed range {_c(terms['range_mC']['min'])} to {_c(terms['range_mC']['max'])}."]
    for f in conn.execute("SELECT * FROM flights WHERE awb_number = %s ORDER BY sched_dep",
                          (c["awb_number"],)) if c["awb_number"] else []:
        dep, arr = f["actual_dep"] or f["sched_dep"], f["actual_arr"] or f["sched_arr"]
        lines.append(f"Flight {f['flight_no']}: departed {_t(int(dep.timestamp()))}, arrived "
                     f"{_t(int(arr.timestamp()))}.")
    cps = {r["kind"]: r for r in conn.execute(
        "SELECT kind, server_received_at FROM checkpoints WHERE shipment_id = %s", (s["id"],))}
    for k, label in (("handover", "Handover to the airline scanned"),
                     ("collection", "Collection from the airline scanned")):
        if k in cps:
            lines.append(f"{label} at {_t(int(cps[k]['server_received_at'].timestamp()))}.")
    lines.append(f"{LEG_TEXT[c['leg']][0]} {_t(leg['start_ts'])} to {_t(leg['end_ts'])}: "
                 f"{_dur(leg['counted_minutes'])} outside the agreed range, peak "
                 f"{_c(leg['peak_mC'])}, {leg['measured_mdm'] / 1000:g} measured degree-minutes.")
    for sp in leg.get("spells") or []:
        if sp.get("counted"):
            lines.append(f"  Spell {_hm(sp['start_ts'])} to {_hm(sp['end_ts'])}, "
                         f"{_dur(sp['seconds'] // 60)}, peak {_c(sp['peak_mC'])}.")
    lines.append(f"Notice deadline {_t(int(c['deadline_at'].timestamp()))}.")
    lines.append(f"Evidence: signed logger records, verification {adj['verification_id']}, "
                 f"terms fingerprint {s['terms_hash'][:16]}.")
    return lines


def template_letter(c: dict, s: dict, lines: list[str], to_name: str) -> dict:
    """Code-written fallback: the sheet itself, framed as a notice. Always passes the check."""
    claimant = s["exporter_name"] if c["bearer"] == "exporter" else s["importer_name"]
    body = ("Dear Sir or Madam,\n\nWe give notice of a claim for damage to perishable cargo "
            f"carried under air waybill {c['awb_number'] or '(not recorded)'}. The signed "
            "temperature log shows the cargo outside the agreed range while in your care:\n\n"
            + "\n".join(f"- {x.strip()}" for x in lines[3:-1])
            + f"\n\nAmount claimed: {PLACEHOLDER}.\n\nThe evidence pack (signed log extract, "
            "scans, airline status records and how to verify the signatures) accompanies this "
            "notice; its sha256 fingerprint is given below. "
            f"Please acknowledge receipt.\n\nYours faithfully,\n{claimant}")
    return {"source": "template", "narrative": " ".join(x.strip() for x in lines[3:-1]),
            "letter": {"to": to_name, "subject": f"Notice of claim: air waybill "
                       f"{c['awb_number'] or '(not recorded)'}, temperature damage",
                       "body": body}}


def letter_check(out: dict, sheet_text: str) -> str | None:
    L = out["letter"]
    texts = [out["narrative"], L["to"], L["subject"], L["body"]]
    if PLACEHOLDER not in L["body"]:
        return f"the amount placeholder {PLACEHOLDER} is missing"
    if re.search(r"[$€£₹]|\b(USD|EUR|AED|INR|GBP)\b", " ".join(texts)):
        return "a money amount or currency appears (the claimant states the amount)"
    if len(out["narrative"].split()) > 140 or len(L["body"].split()) > 300:
        return "too long"
    for t in texts:
        bad = numbers_check.unknown(t, sheet_text)
        if bad:
            return "numbers not in the facts: " + ", ".join(bad[:5])
    return None


# --- pack PDF ------------------------------------------------------------------------------------

def _latin(s: Any) -> str:
    return str(s).replace("−", "-").replace("→", "->").replace("–", "-").replace("—", "-") \
        .encode("latin-1", "replace").decode("latin-1")


def build_pack(conn, c: dict, s: dict, adj: dict, lines: list[str]) -> bytes:
    from fpdf import FPDF
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, margin=15)
    pdf.set_title(_latin(f"ColdProof claim pack {c['id']}"))
    pdf.set_creator("ColdProof")

    def h(text, size=13):
        pdf.set_font("Helvetica", "B", size)
        pdf.multi_cell(0, 7, _latin(text), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)

    def p(text, size=9.5, mono=False):
        pdf.set_font("Courier" if mono else "Helvetica", "", size)
        pdf.multi_cell(0, 4.8, _latin(text), new_x="LMARGIN", new_y="NEXT")

    replay = conn.execute("SELECT 1 FROM checkpoints WHERE shipment_id = %s AND replay LIMIT 1",
                          (s["id"],)).fetchone() is not None
    mock = conn.execute("SELECT 1 FROM carrier_events WHERE awb_number = %s AND source LIKE"
                        " 'mock_feed%%' LIMIT 1", (c["awb_number"],)).fetchone() is not None

    pdf.add_page()
    h("ColdProof - evidence pack for a cargo claim", 16)
    if replay or mock:
        p("DEMO: " + ("scans replayed with scenario times; " if replay else "")
          + ("airline status from a labelled mock feed." if mock else ""), 9)
    p(f"Claim {c['id']}  |  generated {datetime.now(UTC):%d %b %Y %H:%M UTC}")
    pdf.ln(2)
    h("1. Summary")
    for line in lines:
        p(line.strip())
    pdf.ln(2)

    h("2. Verification")
    ver = conn.execute("SELECT * FROM verifications WHERE id = %s",
                       (adj["verification_id"],)).fetchone()
    if ver:
        p(f"Verdict: {ver['verdict']}  |  rules {ver['rules_version']}  |  input hash "
          f"{ver['input_hash']}")
    p(f"Terms fingerprint (sha256): {s['terms_hash']}")
    by_kind: dict[str, list] = {}
    for g in conn.execute("SELECT guardrail, result, detail_json FROM guardrail_results"
                          " WHERE shipment_id = %s ORDER BY id", (s["id"],)):
        by_kind.setdefault((g["detail_json"] or {}).get("kind") or "shipment", []).append(g)
    for kind, gs in by_kind.items():
        bad = [g for g in gs if g["result"] != "pass"]
        names = ", ".join(sorted({g["guardrail"] for g in gs}, key=lambda x: int(x[1:])))
        p(f"{kind.title()} scan: {names}: " + ("all pass" if not bad else "; ".join(
            f"{g['guardrail']} {g['result']} ({((g['detail_json'] or {}).get('why') or '')[:120]})"
            for g in bad)), 9)
    pdf.ln(2)

    h("3. Scans at the airline (server time, location, photo)")
    for cp in conn.execute("SELECT c.*, p.bytes AS photo, p.sha256 AS psha FROM checkpoints c"
                           " LEFT JOIN photos p ON p.checkpoint_id = c.id WHERE c.shipment_id"
                           " = %s AND c.kind IN ('handover', 'collection') ORDER BY"
                           " c.chain_seq", (s["id"],)):
        gps = (f"{cp['gps_lat_e7'] / 1e7:.5f}, {cp['gps_lng_e7'] / 1e7:.5f} "
               f"(+/- {cp['gps_accuracy_m']} m)" if cp["gps_lat_e7"] is not None else "no GPS")
        p(f"{cp['kind'].title()}: server {_t(int(cp['server_received_at'].timestamp()))}; "
          f"logger record #{cp['chain_seq']} at {_t(cp['logger_ts'])}; {gps}; geofence "
          f"{(cp['geofence_json'] or {}).get('result', '-')}; AWB {cp['awb_number'] or '-'}"
          + ("; REPLAYED" if cp["replay"] else ""))
        p(f"Logger chain head {cp['chain_head']}", 8, mono=True)
        if cp["photo"]:
            p(f"Photo sha256 {cp['psha']}", 8, mono=True)
            try:
                import io
                pdf.image(io.BytesIO(bytes(cp["photo"])), w=45)
            except Exception:  # noqa: BLE001 - a photo that will not render is still hashed
                p("(photo not rendered; hash above)", 8)
        pdf.ln(2)

    h("4. Airline status records")
    for e in conn.execute("SELECT * FROM carrier_events WHERE awb_number = %s ORDER BY event_at",
                          (c["awb_number"],)) if c["awb_number"] else []:
        p(f"{e['status_code']}  {e['station']}  {_t(int(e['event_at'].timestamp()))}  "
          f"(source {e['source']})")
    pdf.ln(2)

    facts_leg = next(x for x in adj["explanation_facts_json"]["legs"] if x["leg"] == c["leg"])
    h(f"5. Signed logger records for the {LEG_TEXT[c['leg']][0].lower()}")
    p("Each line: sequence, logger time (UTC), temperature, record hash. Every record is signed "
      "by the logger's key (section 6); the hashes chain each record to the one before.", 8.5)
    for r in conn.execute("SELECT seq, ts, type, temp_mc, hash FROM readings WHERE shipment_id"
                          " = %s AND device_id = %s AND ts BETWEEN %s AND %s ORDER BY seq",
                          (s["id"], facts_leg["device_id"], facts_leg["start_ts"],
                           facts_leg["end_ts"])):
        t = "" if r["temp_mc"] is None else f"{r['temp_mc'] / 1000:7.3f} C"
        p(f"{r['seq']:>6}  {datetime.fromtimestamp(r['ts'], UTC):%d %b %H:%M:%S}  {t:>10}  "
          f"{r['type'][:10]:<10}  {r['hash'][:32]}", 7.5, mono=True)
    pdf.ln(2)

    h("6. How to verify the signatures yourself")
    dev = conn.execute("SELECT * FROM devices WHERE id = %s", (facts_leg["device_id"],)
                       ).fetchone()
    p(f"Logger {facts_leg['device_id']} public key (P-256):")
    if dev:
        p(dev["public_key_pem"], 7.5, mono=True)
    p("Each record is canonical JSON (sorted keys, no spaces); its hash is sha256 of those bytes "
      "and its signature is ECDSA P-256 over the same bytes. The full signed log is available "
      f"from the shipment's evidence page: shipment {s['id']}.", 8.5)
    return bytes(pdf.output())


# --- draft / send / expire --------------------------------------------------------------------------

def draft(conn, claim_id: str, user_id: str) -> dict:
    conn.commit()             # no row lock may be held through the model call and PDF build
    with conn.transaction():
        c, s, adj = _load(conn, claim_id, lock=True)
        side = _side(conn, user_id, s)
        if side not in (c["bearer"], "admin"):
            raise ClaimError(403, f"only the {c['bearer']} (who bears this leg) can prepare "
                             "this claim")
        if c["status"] != "OPEN":
            raise ClaimError(409, f"the claim is {c['status']}")
        if c["deadline_at"] <= datetime.now(UTC):
            raise ClaimError(409, "the notice deadline has passed")
    lines = sheet(conn, c, s, adj)
    text = "\n".join(lines)
    to_name = (f"{_airline(conn, c['awb_number']) or 'The airline'}, Cargo Claims"
               if c["against"] == "airline" else "The cargo insurer, Claims Department")
    res = gateway.call(conn, purpose="claim_letter", prompt_version=PROMPT_VERSION,
                       system=SYSTEM, user=f"<facts>\n{text}\n</facts>\n\nDraft the claim.",
                       schema=SCHEMA, shipment_id=s["id"], effort="low")
    failure = res.reason if not res.ok else letter_check(res.data, text)
    letter = ({"source": "ai", "model": res.model, "prompt_version": PROMPT_VERSION,
               **res.data} if not failure else
              {**template_letter(c, s, lines, to_name), "ai_failure": failure})
    pdf = build_pack(conn, c, s, adj, lines)
    sha = hashlib.sha256(pdf).hexdigest()
    with conn.transaction():
        c2 = conn.execute("SELECT status FROM claims WHERE id = %s FOR UPDATE",
                          (claim_id,)).fetchone()
        if c2["status"] != "OPEN":
            raise ClaimError(409, f"the claim is {c2['status']}")
        if c["deadline_at"] <= datetime.now(UTC):
            raise ClaimError(409, "the notice deadline passed while the pack was being prepared")
        pid = new_id("cpk")
        conn.execute("INSERT INTO claim_packs (id, claim_id, sha256, pdf, created_by)"
                     " VALUES (%s, %s, %s, %s, %s)", (pid, claim_id, sha, pdf, user_id))
        conn.execute("UPDATE claims SET pack_sha256 = %s, pack_url = %s, letter_draft = %s"
                     " WHERE id = %s", (sha, f"/claims/{claim_id}/pack.pdf", Jsonb(letter),
                                        claim_id))
        audit.append(conn, f"user:{user_id}", "claim.prepared", {
            "claim_id": claim_id, "pack_id": pid, "pack_sha256": sha,
            "letter_source": letter["source"], "letter_sha256": canonical_hash(letter),
            "ai_failure": failure}, shipment_id=s["id"])
        claim_machine.fire(conn, claim_id, "draft", f"user:{user_id}",
                           {"pack_sha256": sha, "letter_source": letter["source"],
                            "ai_failure": failure})
    return {"claim_id": claim_id, "status": "DRAFTED", "pack_sha256": sha,
            "letter_source": letter["source"], "ai_failure": failure,
            "ai_unavailable": not res.ok}


def send(conn, claim_id: str, user_id: str, to_email: str, subject: str, body: str) -> dict:
    to_email, body = (to_email or "").strip(), (body or "").strip()
    subject = " ".join((subject or "").split())            # one line: no header breaks
    if not EMAIL.match(to_email):
        raise ClaimError(422, "enter the claims desk's e-mail address")
    if not 5 <= len(subject) <= 200 or not 20 <= len(body) <= 8000:
        raise ClaimError(422, "subject 5-200 characters, letter 20-8000 characters")
    if PLACEHOLDER in body:
        raise ClaimError(422, f"replace {PLACEHOLDER} with the amount you are claiming")
    with conn.transaction():
        c, s, adj = _load(conn, claim_id, lock=True)
        if _side(conn, user_id, s) != c["bearer"]:
            raise ClaimError(403, f"only the {c['bearer']} (who bears this leg) sends this claim")
        if c["status"] != "DRAFTED":
            raise ClaimError(409, f"the claim is {c['status']}; prepare the pack first"
                             if c["status"] == "OPEN" else f"the claim is {c['status']}")
        if c["deadline_at"] <= datetime.now(UTC):
            raise ClaimError(409, "the notice deadline has passed")
        draft_l = (c["letter_draft"] or {}).get("letter") or {}
        sent = {"to_email": to_email, "subject": subject, "body": body,
                "edited": subject != draft_l.get("subject") or body != draft_l.get("body"),
                "pack_sha256": c["pack_sha256"]}
        conn.execute("UPDATE claims SET letter_sent = %s, sent_to = %s, sent_by = %s,"
                     " sent_at = now() WHERE id = %s",
                     (Jsonb(sent), to_email, user_id, claim_id))
        link = f"/claims/{claim_id}/pack.pdf"
        conn.execute("INSERT INTO outbox (id, shipment_id, to_party, to_email, kind, subject,"
                     " body) VALUES (%s, %s, %s, %s, 'claim', %s, %s)",
                     (new_id("msg"), s["id"], c["against"], to_email, subject,
                      body + f"\n\nAttachment: coldproof-claim-{claim_id}.pdf (evidence pack, "
                      f"sha256 {c['pack_sha256']}; stored at {link})"))
        audit.append(conn, f"user:{user_id}", "claim.sent", {
            "claim_id": claim_id, "to_email": to_email, "pack_sha256": c["pack_sha256"],
            "letter_sha256": canonical_hash(sent), "edited": sent["edited"]},
            shipment_id=s["id"])
        claim_machine.fire(conn, claim_id, "send", f"user:{user_id}",
                           {"to": to_email, "pack_sha256": c["pack_sha256"],
                            "edited": sent["edited"]})
        conn.execute("INSERT INTO meter_events (identifier, meter, shipment_id, exporter_id)"
                     " VALUES (%s, 'claim_packs_sent', %s, %s) ON CONFLICT DO NOTHING",
                     (f"claim_packs_sent:{claim_id}", s["id"], s["exporter_id"]))
    return {"claim_id": claim_id, "status": "SENT"}


def expire_due(conn, actor: str = "job:claims") -> list[str]:
    out = []
    for r in conn.execute("SELECT id FROM claims WHERE status IN ('OPEN', 'DRAFTED')"
                          " AND deadline_at <= now()").fetchall():
        try:
            with conn.transaction():
                row = conn.execute("SELECT status, deadline_at FROM claims WHERE id = %s"
                                   " FOR UPDATE", (r["id"],)).fetchone()
                if row["status"] not in ("OPEN", "DRAFTED"):
                    continue                     # sent (or expired) meanwhile
                claim_machine.fire(conn, r["id"], "expire", actor, {})
            out.append(r["id"])
        except Exception:  # noqa: BLE001 - one claim never stops the others
            continue
    return out


def pack(conn, claim_id: str, user_id: str) -> tuple[bytes, str]:
    c, s, _ = _load(conn, claim_id)
    if _side(conn, user_id, s) not in (c["bearer"], "admin"):
        raise ClaimError(404, "claim not found")
    row = conn.execute("SELECT pdf, sha256 FROM claim_packs WHERE claim_id = %s AND sha256 = %s"
                       " ORDER BY created_at DESC LIMIT 1",
                       (claim_id, c["pack_sha256"])).fetchone()
    if row is None:
        raise ClaimError(404, "no pack yet")
    return bytes(row["pdf"]), row["sha256"]


def for_shipment(conn, sid: str) -> list[dict]:
    return conn.execute("SELECT * FROM claims WHERE shipment_id = %s ORDER BY created_at",
                        (sid,)).fetchall()
