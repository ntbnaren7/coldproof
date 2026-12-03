"""Frozen terms body (HANDOFF 10.1): strict validation + the worked-example template.

The rules engine reads only a body that passes `validate`. Every number is an integer (money in
minor units, temperatures in millidegrees, durations in seconds, percentages in basis points).
"""

from typing import Any

SCHEMA = "coldproof.terms.v1"
LEGS = ("exporter", "carrier", "importer")
PARTIES = ("exporter", "importer")

# Who bears the carrier (airline) leg under each supported Incoterm (2020). Exporter leg is
# always the exporter's and importer leg always the importer's; `guarantee_whole_trip` makes
# every leg the exporter's.
CARRIER_LEG_BEARER = {"FCA": "importer", "CPT": "importer", "CIP": "importer",
                      "DAP": "exporter", "DPU": "exporter", "DDP": "exporter"}
# The party who can file against the airline/insurer for a carrier-leg loss.
CLAIM_AGAINST = {"CIP": "insurer"}      # CIP: seller buys cargo insurance for the buyer

GAP_ASSUMPTIONS = ("last_deviation_or_max_plus_4000mC",)
MISSING_SCAN_RULES = ("party_who_should_have_scanned_bears",)
TWO_LOGGER_RULES = ("worse",)
DISCOUNT_BASES = ("goods_value",)


def default_leg_bearer(incoterm: str, guarantee_whole_trip: bool = False) -> dict[str, str]:
    if guarantee_whole_trip:
        return {leg: "exporter" for leg in LEGS}
    return {"exporter": "exporter", "carrier": CARRIER_LEG_BEARER[incoterm],
            "importer": "importer"}


def round_half_up(num: int, den: int) -> int:
    return (num + den // 2) // den


def deposit_minor(body: dict[str, Any]) -> int:
    """Deposit amount from frozen terms. The single source for the Checkout amount, the
    invoice credit line and the rules engine (they must agree to the cent)."""
    return round_half_up(body["goods_value_minor"] * body["deposit_pct_bp"], 10_000)


def summary(body: dict[str, Any]) -> str:
    """One-line human summary of the commercial terms (quote description, accept page)."""
    rng = body["range_mC"]
    c = lambda mc: f"{mc / 1000:g}"          # noqa: E731  display only, never hashed
    return (f"{body['incoterm']['code']} {body['incoterm']['place']}; range {c(rng['min'])}-"
            f"{c(rng['max'])} C, tolerance {body['tolerance_s'] // 60} min; deposit "
            f"{body['deposit_pct_bp'] / 100:g}%; adjustment cap {body['cap_bp'] / 100:g}%"
            + ("; exporter guarantees the whole trip" if body["guarantee_whole_trip"] else ""))


def worked_example(**over: Any) -> dict[str, Any]:
    """The 10.1 body (FCA, $8,000, 30% deposit). Used by tests and as the form's starting point."""
    body: dict[str, Any] = {
        "schema": SCHEMA,
        "product": "chilled_seafood",
        "range_mC": {"min": 0, "max": 4000},
        "tolerance_s": 900,
        "interval_s": 300,
        "incoterm": {"code": "FCA", "place": "COK airport"},
        "leg_bearer": default_leg_bearer("FCA"),
        "guarantee_whole_trip": False,
        "tiers": [
            {"from_mdm": 0, "pct_bp": 0},
            {"from_mdm": 60000, "pct_bp": 300},
            {"from_mdm": 180000, "pct_bp": 800},
            {"from_mdm": 480000, "pct_bp": 1500},
            {"from_mdm": 1200000, "pct_bp": 3000},
        ],
        "cap_bp": 3000,
        "discount_base": "goods_value",
        "two_logger_rule": "worse",
        "gap_rule": {"max_gap_s": 900, "assume": "last_deviation_or_max_plus_4000mC"},
        "missing_scan_rule": "party_who_should_have_scanned_bears",
        "review_window_s": 172800,
        "failed_log": {"manual_review_days": 7, "fallback_tier_index": 2},
        "carrier_scan_tolerance_s": 3600,
        "deposit_pct_bp": 3000,
        "currency": "usd",
        "goods_value_minor": 800000,
    }
    body.update(over)
    return body


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate(body: Any) -> list[str]:
    """All problems with a terms body (empty list = usable by the rules engine)."""
    if not isinstance(body, dict):
        return ["terms body must be an object"]
    e: list[str] = []

    def need_int(path: str, v: Any, lo: int, hi: int) -> None:
        if not _int(v) or not lo <= v <= hi:
            e.append(f"{path} must be an integer in {lo}..{hi}")

    if body.get("schema") != SCHEMA:
        e.append(f"schema must be {SCHEMA!r}")
    if not isinstance(body.get("product"), str) or not 0 < len(body["product"]) <= 64:
        e.append("product is required (at most 64 characters)")
    rng = body.get("range_mC")
    if not isinstance(rng, dict) or not (_int(rng.get("min")) and _int(rng.get("max"))):
        e.append("range_mC must be {min, max} in integer millidegrees")
    elif not -80_000 <= rng["min"] < rng["max"] <= 80_000:
        e.append("range_mC needs -80000 <= min < max <= 80000")
    need_int("tolerance_s", body.get("tolerance_s"), 0, 86_400)
    need_int("interval_s", body.get("interval_s"), 1, 86_400)

    inco = body.get("incoterm")
    code = inco.get("code") if isinstance(inco, dict) else None
    if not isinstance(code, str):
        code = None
    if code not in CARRIER_LEG_BEARER:
        e.append(f"incoterm.code must be one of {sorted(CARRIER_LEG_BEARER)} (air freight)")
    if not isinstance(inco, dict) or set(inco) != {"code", "place"} or \
            not isinstance(inco.get("place"), str) or not 0 < len(inco["place"]) <= 120:
        e.append("incoterm must be {code, place} with a place of at most 120 characters")
    gwt = body.get("guarantee_whole_trip")
    if not isinstance(gwt, bool):
        e.append("guarantee_whole_trip must be true or false")
    lb = body.get("leg_bearer")
    if not isinstance(lb, dict) or set(lb) != set(LEGS) or any(v not in PARTIES
                                                              for v in lb.values()):
        e.append(f"leg_bearer must map {LEGS} to exporter/importer")
    elif code in CARRIER_LEG_BEARER and isinstance(gwt, bool) and \
            lb != default_leg_bearer(code, gwt):
        # Leg bearers follow the Incoterm (rule 21: never set by AI or by hand). An exporter
        # who wants to carry more risk uses guarantee_whole_trip.
        e.append(f"leg_bearer must be {default_leg_bearer(code, gwt)} for {code}"
                 + (" with guarantee_whole_trip" if gwt else ""))

    tiers = body.get("tiers")
    cap = body.get("cap_bp")
    need_int("cap_bp", cap, 0, 10_000)
    if not isinstance(tiers, list) or not 0 < len(tiers) <= 12:
        e.append("tiers must be a list of 1..12 tiers")
    else:
        prev = -1
        for i, t in enumerate(tiers):
            if not isinstance(t, dict) or set(t) != {"from_mdm", "pct_bp"} or \
                    not _int(t["from_mdm"]) or not _int(t["pct_bp"]):
                e.append(f"tiers[{i}] must be {{from_mdm, pct_bp}} integers")
                break
            if i == 0 and t["from_mdm"] != 0:
                e.append("tiers[0].from_mdm must be 0")
            if t["from_mdm"] > 10**12:
                e.append(f"tiers[{i}].from_mdm is unreasonably large")
            if t["from_mdm"] <= prev:
                e.append("tiers must be in strictly increasing from_mdm order")
            if not 0 <= t["pct_bp"] <= 10_000:
                e.append(f"tiers[{i}].pct_bp must be 0..10000")
            elif _int(cap) and t["pct_bp"] > cap:
                e.append(f"tiers[{i}].pct_bp exceeds cap_bp")
            prev = t["from_mdm"]
        else:
            pcts = [t["pct_bp"] for t in tiers]
            if pcts != sorted(pcts):
                e.append("tier percentages must not decrease")

    if body.get("discount_base") not in DISCOUNT_BASES:
        e.append(f"discount_base must be one of {DISCOUNT_BASES}")
    if body.get("two_logger_rule") not in TWO_LOGGER_RULES:
        e.append(f"two_logger_rule must be one of {TWO_LOGGER_RULES}")
    gap = body.get("gap_rule")
    if not isinstance(gap, dict) or gap.get("assume") not in GAP_ASSUMPTIONS:
        e.append(f"gap_rule.assume must be one of {GAP_ASSUMPTIONS}")
    else:
        need_int("gap_rule.max_gap_s", gap.get("max_gap_s"), 1, 86_400)
    if body.get("missing_scan_rule") not in MISSING_SCAN_RULES:
        e.append(f"missing_scan_rule must be one of {MISSING_SCAN_RULES}")
    need_int("review_window_s", body.get("review_window_s"), 0, 30 * 86_400)
    fl = body.get("failed_log")
    if not isinstance(fl, dict):
        e.append("failed_log must be {manual_review_days, fallback_tier_index}")
    else:
        need_int("failed_log.manual_review_days", fl.get("manual_review_days"), 1, 90)
        n = len(tiers) - 1 if isinstance(tiers, list) and tiers else 0
        need_int("failed_log.fallback_tier_index", fl.get("fallback_tier_index"), 0, n)
    need_int("carrier_scan_tolerance_s", body.get("carrier_scan_tolerance_s"), 0, 86_400)
    need_int("deposit_pct_bp", body.get("deposit_pct_bp"), 0, 10_000)
    cur = body.get("currency")
    if not (isinstance(cur, str) and len(cur) == 3 and cur.isalpha() and cur.islower()):
        e.append("currency must be a lowercase ISO 4217 code")
    need_int("goods_value_minor", body.get("goods_value_minor"), 1, 10**12)
    ver = body.get("verifier")
    if ver is not None:
        from app.verifier.core import Config       # local import: verifier does not need rules
        if not isinstance(ver, dict) or any(
                k not in Config.__dataclass_fields__ or not _int(v) or not 0 < v <= 10**7
                for k, v in ver.items()):
            e.append("verifier overrides must be known threshold names with positive integers")
    known = {"schema", "product", "range_mC", "tolerance_s", "interval_s", "incoterm",
             "leg_bearer", "guarantee_whole_trip", "tiers", "cap_bp", "discount_base",
             "two_logger_rule", "gap_rule", "missing_scan_rule", "review_window_s", "failed_log",
             "carrier_scan_tolerance_s", "deposit_pct_bp", "currency", "goods_value_minor",
             "verifier"}
    extra = sorted(set(body) - known)
    if extra:
        e.append(f"unknown fields: {extra}")
    return e
