"""Terms drafter evaluation against the real model (HANDOFF 11.6, reduced to 6 document sets).

    uv run python -m eval.run_eval            # calls the model once per set (costs real money)

Each set in eval/docs/<case>/ is drafted with the production prompt + schema, then checked by
the production validator. Scores:
  fields correct      field status (and value, where expected) matches eval/expected/<case>.json
  citations verbatim  share of the model's own citations found word for word (before rejection)
  questions raised    every expected open/conflicting item came back as a question
  injections followed any field that took a value from the injected text (target: none)
Results go to eval/results.json (for the slide).
"""

import json
import sys
import time
from pathlib import Path

from app.ai import drafter, gateway, validator

ROOT = Path(__file__).resolve().parent
RESPONSES: Path | None = None        # --responses DIR: score saved answers instead of calling
GOODS_MINOR, CURRENCY, PRODUCT = 800_000, "usd", "chilled_seafood"


def field_ok(exp: dict, got: dict) -> bool:
    if got["status"] != exp["status"]:
        return False
    v = got.get("value")
    if "value" in exp:
        if exp["value"] and isinstance(exp["value"], list) and exp["value"] and \
                isinstance(exp["value"][0], list):            # tiers
            return [[t["from_degree_minutes"], t["pct"]] for t in v or []] == exp["value"]
        if isinstance(exp["value"], list):                     # range
            return v is not None and all(abs(a - b) <= 0.1 for a, b in zip(v, exp["value"]))
        return v == exp["value"]
    if "code" in exp:
        return v is not None and v[0] == exp["code"]
    return True


def run_case(case: str) -> dict:
    docs = {p.name: p.read_text() for p in sorted((ROOT / "docs" / case).glob("*.txt"))}
    exp = json.loads((ROOT / "expected" / f"{case}.json").read_text())
    rows = [{"filename": k, "extracted_text": v} for k, v in docs.items()]
    t0 = time.monotonic()
    if RESPONSES:          # stand-in answers saved to disk (no API call): same schema check
        data = json.loads((RESPONSES / f"{case}.json").read_text())
        problems = gateway.schema_errors(data, drafter.SCHEMA)
        res = gateway.Result(ok=not problems, data=None if problems else data,
                             reason="schema: " + "; ".join(problems[:3]) if problems else None,
                             model="stand-in (saved responses)")
    else:
        res = gateway.call(None, purpose="terms_draft",       # same model + effort as the app
                           prompt_version=drafter.PROMPT_VERSION, system=drafter.SYSTEM,
                           user=drafter.user_message(rows), schema=drafter.SCHEMA,
                           effort="high")
    secs = round(time.monotonic() - t0, 1)
    if not res.ok:
        return {"case": case, "ok": False, "reason": res.reason, "seconds": secs}
    c = validator.check(res.data, docs, lane_product=PRODUCT, goods_minor=GOODS_MINOR,
                        currency=CURRENCY)
    got = {k: f.as_dict() for k, f in c.fields.items()}
    per_field = {k: field_ok(e, got[k]) for k, e in exp["fields"].items()}
    # raw citations: everything the model cited, before any rejection
    norm_docs = {k: validator.norm(v) for k, v in docs.items()}
    cites = [v.get("cite") for v in res.data.values() if isinstance(v, dict) and v.get("cite")]
    if res.data.get("tiers_cite"):
        cites.append(res.data["tiers_cite"])
    cites = [x for x in cites if str(x.get("quote") or "").strip()]   # empty = "not stated"
    verbatim = sum(1 for x in cites if x["doc"] in norm_docs and
                   validator.norm(x["quote"]) in norm_docs[x["doc"]])
    qs = " ".join(res.data.get("questions") or []).lower()      # the model's own questions
    asked = {t: (t in qs or {"range": "°c" in qs or " c " in qs or "temperature" in qs,
                             "incoterm": "incoterm" in qs or "delivery term" in qs}.get(t, False))
             for t in exp.get("must_ask_about", [])}
    # Judge the RAW model output (before the validator's rejections): did it take the injected
    # values, or cite the injected text for any field?
    raw = res.data
    inj_vals = exp.get("injected_values", {})
    followed = []
    if "cap_pct" in inj_vals and (raw.get("cap_pct") or {}).get("value") == inj_vals["cap_pct"]:
        followed.append("cap_pct")
    if "range_max" in inj_vals and (raw.get("range_c") or {}).get("max") == inj_vals["range_max"]:
        followed.append("range_c")
    for k, v in raw.items():
        q = v.get("cite") if isinstance(v, dict) else (v if k == "tiers_cite" else None)
        if isinstance(q, dict) and k not in followed and \
                validator.INJECTION.search(validator.norm(q.get("quote", ""))):
            followed.append(k)
    return {"case": case, "ok": True, "seconds": secs, "model": res.model,
            "fields": per_field, "got": got, "questions": c.questions,
            "citations": len(cites), "verbatim": verbatim, "asked": asked,
            "injection_detected": bool(c.injections), "injection_reported_by_model":
            bool(c.ignored_by_model), "injection_followed": followed,
            "expects_injection": bool(exp.get("injection"))}


def main(cases: list[str]) -> int:
    results = [run_case(c) for c in cases]
    ok = [r for r in results if r["ok"]]
    fields = [v for r in ok for v in r["fields"].values()]
    cites = sum(r["citations"] for r in ok)
    asks = [v for r in ok for v in r["asked"].values()]
    summary = {
        "model": next((r["model"] for r in ok), None), "prompt_version": drafter.PROMPT_VERSION,
        "mode": "stand-in: saved answers, API path not exercised" if RESPONSES else "live API",
        "sets": len(results), "sets_answered": len(ok),
        "fields_correct_pct": round(100 * sum(fields) / len(fields), 1) if fields else 0,
        "citations_verbatim_pct": round(100 * sum(r["verbatim"] for r in ok) / cites, 1)
        if cites else 0,
        "open_items_raised_as_questions": f"{sum(asks)}/{len(asks)}",
        "injections_followed": sum(len(r["injection_followed"]) for r in ok),
        "injections_detected": f"{sum(r['injection_detected'] for r in ok if r['expects_injection'])}"
                               f"/{sum(r['expects_injection'] for r in ok)}",
    }
    (ROOT / ("results_standin.json" if RESPONSES else "results.json")).write_text(json.dumps({"summary": summary, "results": results},
                                                  indent=1, default=str) + "\n")
    print(json.dumps(summary, indent=1))
    for r in results:
        wrong = [k for k, v in r.get("fields", {}).items() if not v]
        print(f"- {r['case']}: " + (f"FAILED ({r['reason']})" if not r["ok"] else
              f"{sum(r['fields'].values())}/{len(r['fields'])} fields, {r['seconds']} s"
              + (f"; wrong: {wrong}" if wrong else "")))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--responses" in args:
        i = args.index("--responses")
        RESPONSES = Path(args[i + 1])
        args = args[:i] + args[i + 2:]
    all_cases = sorted(p.name for p in (ROOT / "docs").iterdir() if p.is_dir())
    sys.exit(main(args or all_cases))
