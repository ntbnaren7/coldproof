"""Plain-language explanation of a settlement (HANDOFF 11.3).

Input is ONLY the verified facts (rules engine output + agreed terms), rendered by code into a
facts sheet. The model writes one short paragraph per leg and a summary; the numbers check
then requires every number and time to appear on the sheet. If anything fails (or the model is
unavailable) the page shows the facts sheet itself. The explanation never changes money and
never feeds the invoice.
"""

from datetime import UTC, datetime
from typing import Any

from psycopg.types.json import Jsonb

from app import audit
from app.ai import gateway, numbers_check
from app.canonical import canonical_hash
from app.ids import new_id

PROMPT_VERSION = "explainer-1"
MAX_WORDS = 80
LEG_TEXT = {
    "exporter": ("Exporter's leg", "from dispatch at the packhouse to handover to the airline"),
    "carrier": ("Air leg", "from handover to the airline to collection at the destination"),
    "importer": ("Importer's leg", "from collection to delivery at the importer's cold store"),
}

SYSTEM = """You explain a cold-chain settlement to an exporter and an importer in plain \
English. You receive a facts sheet produced by code from a signed temperature log; it is the \
only source of truth.

Rules:
- Use only numbers, times and dates printed on the facts sheet, written the same way \
(for example "6.3 °C", "95 min", "$640.00", "08:50 UTC"). Do not compute, round, convert or \
add any number of your own. Write numbers in digits, never in words.
- One paragraph per leg (exporter, carrier, importer), at most 60 words each, saying what \
happened on that leg and who bears it. Then a summary of at most 60 words on the money.
- Plain words, no jargon, no blame beyond what the facts say, no advice."""

SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["legs", "summary"],
    "properties": {
        "legs": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["leg", "text"],
            "properties": {"leg": {"type": "string", "enum": list(LEG_TEXT)},
                           "text": {"type": "string"}}}},
        "summary": {"type": "string"},
    },
}


def _t(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%d %b %Y %H:%M UTC")


def _hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%H:%M UTC")


def _dur(minutes: int) -> str:
    return f"{minutes} min" + (f" ({minutes // 60} h {minutes % 60} min)" if minutes >= 60 else "")


def _money(minor: int, cur: str) -> str:
    return f"{'$' if cur == 'usd' else cur.upper() + ' '}{minor / 100:,.2f}"


def _c(mc: int | None) -> str:
    return "no readings" if mc is None else f"{mc / 1000:g} °C"


def sheet(facts: dict, terms: dict) -> list[str]:
    """The facts sheet: the only text the model sees, and the fallback shown to people."""
    cur = facts["currency"]
    rng = terms["range_mC"]
    lines = [f"Agreed range: {_c(rng['min'])} to {_c(rng['max'])}; excursions shorter than "
             f"{terms['tolerance_s'] // 60} min are not counted."]
    for leg in facts["legs"]:
        name, where = LEG_TEXT[leg["leg"]]
        bearer = "the exporter" if leg["bearer"] == "exporter" else "the importer"
        line = (f"{name} ({where}), borne by {bearer}: {_t(leg['start_ts'])} to "
                f"{_t(leg['end_ts'])}. ")
        if leg["mdm"]:
            line += (f"{_dur(leg['counted_minutes'])} counted outside the range; peak "
                     f"{_c(leg['peak_mC'])}; {leg['mdm'] / 1000:g} degree-minutes.")
        else:
            line += f"Stayed within the agreed range (most extreme reading {_c(leg['peak_mC'])})."
        if leg.get("gap_minutes"):
            line += f" {_dur(leg['gap_minutes'])} without readings."
        lines.append(line)
        for sp in leg.get("spells") or []:
            if sp.get("counted"):
                lines.append(f"  Out-of-range spell on this leg: {_hm(sp['start_ts'])} to "
                             f"{_hm(sp['end_ts'])}, {_dur(sp['seconds'] // 60)}, peak "
                             f"{_c(sp['peak_mC'])}.")
    if facts["discount_minor"]:
        lines.append(f"Price adjustment tier {facts['tier']}: {facts['pct_bp'] / 100:g}% of the "
                     f"goods value = {_money(facts['discount_minor'], cur)} off.")
    elif facts.get("exporter_borne_mdm"):
        lines.append("No price adjustment: the time counted on the exporter's legs stayed below "
                     "the first adjustment threshold.")
    else:
        lines.append("No price adjustment: nothing counted on the legs the exporter bears.")
    lines.append(f"Under the agreed rules: goods value {_money(facts['goods_value_minor'], cur)}; "
                 f"deposit paid {_money(facts['deposit_minor'], cur)}; balance due "
                 f"{_money(facts['balance_due_minor'], cur)} (before any change the two parties "
                 "agree later, which the invoice shows).")
    if facts.get("needs_manual_review"):
        lines.append("This settlement needs a person to review it: "
                     + "; ".join(str(r) for r in facts.get("reasons") or []) + ".")
    for c in facts.get("claims") or []:
        lines.append(f"The {c['bearer']} can claim against the {c['against']} for the "
                     f"{LEG_TEXT[c['leg']][0].lower()}; deadline {_t(c['deadline_ts'])}.")
    return lines


def check(out: dict, sheet_text: str) -> str | None:
    """None = pass; else the reason it falls back to the facts sheet."""
    legs = [x["leg"] for x in out.get("legs") or []]
    if sorted(legs) != sorted(LEG_TEXT):
        return "not exactly one paragraph per leg"
    for text in [x["text"] for x in out["legs"]] + [out.get("summary") or ""]:
        if len(text.split()) > MAX_WORDS:
            return f"a paragraph is longer than {MAX_WORDS} words"
        bad = numbers_check.unknown(text, sheet_text)
        if bad:
            return "numbers not in the facts: " + ", ".join(bad[:5])
    return None


def _inputs(conn, sid: str) -> tuple[dict, dict] | None:
    row = conn.execute("SELECT a.explanation_facts_json AS f, t.body_json AS terms"
                       " FROM adjustments a JOIN shipments s ON s.id = a.shipment_id"
                       " JOIN terms t ON t.id = s.terms_id WHERE a.shipment_id = %s",
                       (sid,)).fetchone()
    return (row["f"], row["terms"]) if row else None


def latest(conn, sid: str) -> dict | None:
    """Latest explanation for the CURRENT facts (pass preferred), plus the facts sheet."""
    inp = _inputs(conn, sid)
    if inp is None:
        return None
    facts, terms = inp
    fh = canonical_hash(facts)
    row = conn.execute("SELECT * FROM explanations WHERE shipment_id = %s AND facts_hash = %s"
                       " ORDER BY (numbers_check = 'pass') DESC, created_at DESC LIMIT 1",
                       (sid, fh)).fetchone()
    return {"sheet": sheet(facts, terms), "row": row, "facts_hash": fh}


def explain(conn, sid: str, actor: str) -> dict:
    """Return the passing explanation for these facts, or make one (one model call)."""
    cur = latest(conn, sid)
    if cur is None:
        return {"status": "no_facts"}
    if cur["row"] is not None and cur["row"]["numbers_check"] == "pass":
        return {"status": "pass", "explanation_id": cur["row"]["id"], "cached": True}
    text = "\n".join(cur["sheet"])
    res = gateway.call(conn, purpose="explain", prompt_version=PROMPT_VERSION, system=SYSTEM,
                       user=f"<facts>\n{text}\n</facts>\n\nExplain this settlement.",
                       schema=SCHEMA, shipment_id=sid, effort="low")
    failure = res.reason if not res.ok else check(res.data, text)
    order = list(LEG_TEXT)
    legs = sorted(res.data["legs"], key=lambda x: order.index(x["leg"])) if res.ok else None
    eid = new_id("exp")
    with conn.transaction():
        conn.execute(
            "INSERT INTO explanations (id, shipment_id, text, facts_hash, model, prompt_version,"
            " numbers_check, legs_json, summary, ai_call_id, failure)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (eid, sid, "\n\n".join([x["text"] for x in legs or []] +
                                   [res.data["summary"]] if res.ok else []) or "-",
             cur["facts_hash"], res.model, PROMPT_VERSION, "fail" if failure else "pass",
             Jsonb(legs) if legs else None, res.data["summary"] if res.ok else None,
             res.call_ids[-1] if res.call_ids else None, failure))
        audit.append(conn, actor, "explanation.created",
                     {"explanation_id": eid, "facts_hash": cur["facts_hash"],
                      "numbers_check": "fail" if failure else "pass",
                      "failure": failure}, shipment_id=sid)
    return {"status": "fail" if failure else "pass", "explanation_id": eid, "failure": failure}
