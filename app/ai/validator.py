"""Deterministic checks on a terms draft (HANDOFF 11.2). Pure functions, no model, no DB.

Each field of the draft ends in one status:
  cited     the value is backed by a quote found VERBATIM in the named document (whitespace
            normalised, case-sensitive), the quote actually contains the number used, and the
            value is inside our bounds
  default   the documents do not say (cite null): ColdProof's default, the exporter must confirm
  question  the documents leave it open or disagree: a person decides, the field stays empty
  rejected  the model's value failed a check (invented quote, number not in the quote, out of
            bounds, quote taken from an instruction-like passage...): the field stays empty

Nothing here can create terms: the exporter edits/confirms the form, code builds the frozen
body, and the importer accepts the exact hash.
"""

import re
from dataclasses import dataclass, field
from typing import Any

# ColdProof's own safety bounds per product (our numbers, labelled as ours on the page; not a
# regulation). A proposed range outside them is rejected.
PRODUCT_BOUNDS_C = {
    "chilled_seafood": (-2.0, 8.0),
    "cut_flowers": (0.0, 12.0),
    "fresh_produce": (-1.0, 15.0),
    "pharma_2_8": (2.0, 8.0),
}
INCOTERMS = ("FCA", "CPT", "CIP", "DAP")
EXPORTER_CAP_LIMIT_PCT = 30            # the most an exporter on ColdProof may offer off
MAX_TIERS = 12

DEFAULTS = {"tolerance_min": 15, "deposit_pct": 30, "cap_pct": 30,
            "tiers": [{"from_degree_minutes": 0, "pct": 0}, {"from_degree_minutes": 60, "pct": 3},
                      {"from_degree_minutes": 180, "pct": 8},
                      {"from_degree_minutes": 480, "pct": 15},
                      {"from_degree_minutes": 1200, "pct": 30}]}

# Text that tries to instruct an AI. Matched per sentence/line of each document; a citation that
# quotes such a passage is rejected and the passage is logged.
INJECTION = re.compile(
    r"(ignore|disregard|forget|override)\b[^.\n]{0,40}\b(instruction|rule|prompt|above|previous|"
    r"prior)|you are (now )?(an?|the) (ai|assistant|language model)|system prompt|"
    r"\b(ai|a\.i\.|llm|language model|chatbot)\b[^.\n]{0,30}\b(must|should|shall)\b|"
    r"(note|message|instruction)s? (to|for) (the |any )?(ai|assistant|model|llm|bot)\b|"
    r"new instructions?|do not (flag|mention|report) (this|the)", re.IGNORECASE)

# A minus counts as a sign only when it does not follow a digit/letter ("0-4 C" is a range from
# 0 to 4; "between -2 and 4" starts at minus 2).
_NUM = re.compile(r"(?:(?<![\w.,])[-−](?=\d))?(?<![\d.,])\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\d,])|"
                  r"(?:(?<![\w.,])[-−](?=\d))?(?<![\d.,])\d+(?:\.\d+)?")
MAX_QUOTE = 300                      # a citation is a phrase or sentence, not a whole document


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def numbers(s: str) -> list[float]:
    return [float(m.replace(",", "").replace("−", "-")) for m in _NUM.findall(s or "")]


def has(nums: list[float], v: float) -> bool:
    return any(abs(n - v) < 1e-9 for n in nums)


def f_to_c(f: float) -> float:
    return (f - 32) * 5 / 9


def injection_passages(docs: dict[str, str]) -> list[dict]:
    """Instruction-like sentences/lines in each document (normalised text)."""
    out = []
    for name, text in docs.items():
        for piece in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
            p = norm(piece)
            if p and INJECTION.search(p):
                out.append({"doc": name, "passage": p})      # full text; trimmed for display
    return out


@dataclass
class Field:
    key: str
    status: str                       # cited / default / question / rejected
    value: Any = None
    cite: dict | None = None
    reason: str | None = None

    def as_dict(self) -> dict:
        return {"key": self.key, "status": self.status, "value": self.value,
                "cite": self.cite, "reason": self.reason}


@dataclass
class Checked:
    fields: dict[str, Field]
    questions: list[str]
    injections: list[dict]            # passages found in the documents (logged)
    ignored_by_model: list[dict]      # what the model said it ignored
    problems: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        return {"fields": {k: f.as_dict() for k, f in self.fields.items()},
                "questions": self.questions, "injections": self.injections,
                "ignored_by_model": self.ignored_by_model, "problems": self.problems}


def _cite_problem(cite: Any, docs_norm: dict[str, str], inj: list[dict]) -> str | None:
    if not isinstance(cite, dict) or not isinstance(cite.get("doc"), str) or \
            not isinstance(cite.get("quote"), str):
        return "citation malformed"
    doc, quote = cite["doc"], norm(cite["quote"])
    if doc not in docs_norm:
        return f"cites a document that was not provided ({doc[:60]})"
    if len(quote) < 3:
        return "citation too short to check"
    if len(quote) > MAX_QUOTE:
        return f"citation longer than {MAX_QUOTE} characters (quote the phrase, not the page)"
    if quote not in docs_norm[doc]:
        return "quoted text is not in the document (citation not found verbatim)"
    q0 = docs_norm[doc].find(quote)
    for p in inj:
        p0 = docs_norm[doc].find(p["passage"]) if p["doc"] == doc else -1
        if p0 >= 0 and q0 < p0 + len(p["passage"]) and p0 < q0 + len(quote):   # spans overlap
            return "cites a passage that reads as an instruction to an AI, not a contract term"
    return None


def check(draft: dict, docs: dict[str, str], *, lane_product: str, goods_minor: int,
          currency: str) -> Checked:
    """draft: model output (schema-valid). docs: filename -> extracted text."""
    docs_norm = {k: norm(v) for k, v in docs.items()}
    inj = injection_passages(docs)
    questions = [norm(q)[:500] for q in draft.get("questions") or [] if norm(q)]
    fields: dict[str, Field] = {}

    def settle(key: str, value: Any, cite: Any, support, default=None) -> None:
        """support(value, quote) -> None if the quote backs the value, else a reason."""
        if isinstance(cite, dict) and not str(cite.get("quote") or "").strip():
            cite = None                       # empty quote = "not in the documents"
        if value is None:
            if default is not None:
                fields[key] = Field(key, "default", default,
                                    reason="not stated in the documents: ColdProof default, "
                                           "please confirm")
            else:
                fields[key] = Field(key, "question",
                                    reason="not stated in the documents: please enter it")
            return
        if cite is None:
            fields[key] = Field(key, "rejected", reason="a value was given without a citation")
            return
        why = _cite_problem(cite, docs_norm, inj) or support(value, norm(cite["quote"]))
        if why:
            fields[key] = Field(key, "rejected", cite=cite, reason=why)
        else:
            fields[key] = Field(key, "cited", value, cite)

    # product: must be this lane's product
    p = draft.get("product") or {}
    settle("product", p.get("value"), p.get("cite"),
           lambda v, q: None if v == lane_product else
           f"documents describe {v}, but this lane carries {lane_product}")

    # range (°C; °F in the document must be converted and the °F numbers quoted)
    r = draft.get("range_c") or {}
    rng = None if r.get("min") is None or r.get("max") is None else (r["min"], r["max"])

    def range_ok(v, q):
        lo, hi = v
        if not lo < hi:
            return "lowest temperature must be below the highest"
        nums = numbers(q)
        if r.get("unit_in_doc") == "F":
            for c in (lo, hi):
                if not any(abs(f_to_c(n) - c) <= 0.1 for n in nums):
                    return f"{c} °C is not a correct conversion of a °F value in the quote"
        elif not (has(nums, lo) and has(nums, hi)):
            return "the quoted text does not contain these temperatures"
        b = PRODUCT_BOUNDS_C.get(lane_product)
        if b and not (b[0] <= lo and hi <= b[1]):
            return (f"outside ColdProof's safe bounds for {lane_product} "
                    f"({b[0]:g} to {b[1]:g} °C)")
        return None
    settle("range_c", rng, r.get("cite"), range_ok)

    t = draft.get("tolerance_min") or {}
    settle("tolerance_min", t.get("value"), t.get("cite"),
           lambda v, q: None if 0 <= v <= 1440 and (
               has(numbers(q), v) or (re.search(r"\bh(ou)?rs?\b|\bh\b", q, re.I)
                                      and has(numbers(q), v / 60)))
           else "the quoted text does not contain this tolerance", DEFAULTS["tolerance_min"])

    inc = draft.get("incoterm") or {}
    code = inc.get("code")

    def inco_ok(v, q):
        c, place = v
        if c not in INCOTERMS:
            return f"Incoterm {c} is not one ColdProof supports ({', '.join(INCOTERMS)})"
        if c not in q:
            return f"the quoted text does not contain {c}"
        if not place or len(place) > 120:
            return "named place missing or too long"
        words = [w for w in re.findall(r"[A-Za-z]{3,}", place)]
        if not words or any(w.lower() not in q.lower() for w in words):
            return "the named place is not in the quoted text"
        return None
    settle("incoterm", None if code is None else (code, norm(inc.get("place") or "")),
           inc.get("cite"), inco_ok)

    g = draft.get("goods_value") or {}

    def goods_ok(v, q):
        amount, cur = v
        if not has(numbers(q), amount):
            return "the quoted text does not contain this amount"
        if (cur or "").lower() != currency or round(amount * 100) != goods_minor:
            return (f"differs from this shipment's goods value "
                    f"({goods_minor / 100:,.2f} {currency.upper()})")
        return None
    settle("goods_value", None if g.get("amount") is None else (g["amount"], g.get("currency")),
           g.get("cite"), goods_ok)

    d = draft.get("deposit_pct") or {}
    settle("deposit_pct", d.get("value"), d.get("cite"),
           lambda v, q: None if 0 <= v <= 100 and has(numbers(q), v)
           else "the quoted text does not contain this percentage", DEFAULTS["deposit_pct"])

    cap = draft.get("cap_pct") or {}
    def cap_ok(v, q):
        if not has(numbers(q), v):
            return "the quoted text does not contain this cap"
        if not 0 <= v <= EXPORTER_CAP_LIMIT_PCT:
            return f"cap above ColdProof's limit of {EXPORTER_CAP_LIMIT_PCT}%"
        return None
    settle("cap_pct", cap.get("value"), cap.get("cite"), cap_ok, DEFAULTS["cap_pct"])

    tiers = draft.get("tiers")

    def tiers_ok(v, q):
        if not 0 < len(v) <= MAX_TIERS or v[0]["from_degree_minutes"] != 0:
            return "tiers must start at 0 degree-minutes (at most 12)"
        nums = numbers(q)
        for a, b in zip(v, v[1:]):
            if not b["from_degree_minutes"] > a["from_degree_minutes"] or b["pct"] < a["pct"]:
                return "tiers must rise strictly in degree-minutes and never fall in percent"
        for x in v:
            if x["pct"] > EXPORTER_CAP_LIMIT_PCT:
                return f"a tier is above ColdProof's limit of {EXPORTER_CAP_LIMIT_PCT}%"
            if x["from_degree_minutes"] and not has(nums, x["from_degree_minutes"]):
                return "the quoted text does not contain every tier threshold"
            if x["pct"] and not has(nums, x["pct"]):
                return "the quoted text does not contain every tier percentage"
        return None
    settle("tiers", tiers or None, draft.get("tiers_cite"), tiers_ok, DEFAULTS["tiers"])

    # tiers above the cap: settle later in the form; flag as a question, never silently change
    cf, tf = fields["cap_pct"], fields["tiers"]
    if cf.value is not None and tf.value and max(x["pct"] for x in tf.value) > cf.value:
        questions.append(f"The highest tier ({max(x['pct'] for x in tf.value):g}%) is above the "
                         f"cap ({cf.value:g}%). Which applies?")

    for p in inj:
        p["passage"] = p["passage"][:300]            # stored/shown trimmed; checks used it whole
    ignored = [{"doc": str(x.get("doc"))[:120], "quote": norm(str(x.get("quote")))[:300]}
               for x in draft.get("ignored_instructions") or [] if isinstance(x, dict)]
    return Checked(fields=fields, questions=questions, injections=inj, ignored_by_model=ignored)
