"""Rules engine (HANDOFF 10.2). Pure and versioned: same inputs -> same output (rule 9).

Inputs are VERIFIED evidence only (readings from chains that passed the verifier), the four scan
cut times on the logger clock, and the frozen terms body. Integer arithmetic throughout.

1. Pieces: each reading holds its value for at most `interval_s`; the rest of the time until the
   next reading is a gap piece. Only dispatch -> delivery counts (rule 12).
2. Pieces are cut at the handover and collection times; each piece belongs to one leg.
3. dev_mC = max(temp - max, min - temp, 0).
4. Spells: consecutive out-of-range reading pieces. Tolerance is judged on the WHOLE spell (wall
   time, across legs) and a spell at least `tolerance_s` long counts in full; its minutes then go
   to the leg each piece lies in (decision log 2026-12-03).
5. Gaps longer than gap_rule.max_gap_s count as out of range at the last known deviation, or at
   range max + 4 C if the reading before was in range; borne with the leg they fall in. Shorter
   gaps add nothing and do not break a spell.
6. mdm per leg = floor(sum(dev_mC * seconds) / 60), measured and gap parts floored separately.
7. Two loggers: per leg, the logger with the higher MEASURED mdm (two_logger_rule = worse);
   the gap rule applies only to stretches where no logger has readings.
8. Bearer per leg from terms (validated against the Incoterm).
9. Exporter-borne mdm -> highest tier with from_mdm <= mdm (lower-inclusive) -> pct_bp <= cap.
10. Discount = round_half_up(goods * pct_bp / 10000); balance = goods - deposit - discount; a
    deposit larger than the adjusted total -> manual review, never a payout (rule 5).
11. Claims: a MEASURED counted excursion on the carrier leg opens a claim for that leg's bearer
    against the airline (insurer under CIP), deadline = delivery server time + 14 days. Gap-rule
    minutes alone never open a claim: a claim must rest on readings.
"""

from dataclasses import asdict, dataclass, field
from typing import Any

from app.canonical import canonical_hash
from app.rules import terms as terms_mod

RULES_VERSION = "rules-1"
LEGS = terms_mod.LEGS
CLAIM_WINDOW_S = 14 * 86_400        # Montreal Convention damage complaint (verify, HANDOFF 3.6)
GAP_DEFAULT_DEV_MC = 4000           # "range max + 4 C"


class RulesError(ValueError):
    pass


@dataclass(frozen=True)
class Cuts:
    """Logger-clock times of the four scans (decision log: legs cut at checkpoints.logger_ts)."""
    dispatch: int
    handover: int
    collection: int
    delivery: int


@dataclass
class DeviceSeries:
    device_id: str
    readings: list[tuple[int, int]]      # (ts, temp_mC), verified, in seq order


@dataclass
class Spell:
    start_ts: int
    end_ts: int
    seconds: int
    peak_mC: int
    counted: bool
    legs: list[str]


@dataclass
class LegMetrics:
    leg: str
    start_ts: int
    end_ts: int
    bearer: str
    device_id: str | None
    counted_s: int = 0
    measured_mdm: int = 0
    gap_mdm: int = 0
    gap_s: int = 0
    peak_mC: int | None = None
    spells: list[dict[str, Any]] = field(default_factory=list)

    @property
    def mdm(self) -> int:
        return self.measured_mdm + self.gap_mdm


@dataclass
class Claim:
    leg: str
    bearer: str
    against: str
    measured_mdm: int
    counted_minutes: int
    peak_mC: int | None
    deadline_ts: int


@dataclass
class Result:
    legs: dict[str, LegMetrics]
    exporter_mdm: int
    tier_index: int
    pct_bp: int
    goods_value_minor: int
    deposit_minor: int
    discount_minor: int
    balance_minor: int
    currency: str
    claims: list[Claim]
    needs_manual_review: bool
    reasons: list[str]
    input_hash: str
    rules_version: str = RULES_VERSION

    def facts(self) -> dict[str, Any]:
        """The verified facts object (explainer / claims agent / invoice read only this)."""
        return {
            "rules_version": self.rules_version,
            "input_hash": self.input_hash,
            "currency": self.currency,
            "goods_value_minor": self.goods_value_minor,
            "deposit_minor": self.deposit_minor,
            "discount_minor": self.discount_minor,
            "balance_due_minor": self.balance_minor,
            "tier": self.tier_index,
            "pct_bp": self.pct_bp,
            "exporter_borne_mdm": self.exporter_mdm,
            "needs_manual_review": self.needs_manual_review,
            "reasons": list(self.reasons),
            "legs": [{
                "leg": m.leg, "start_ts": m.start_ts, "end_ts": m.end_ts, "bearer": m.bearer,
                "device_id": m.device_id, "counted_minutes": m.counted_s // 60,
                "peak_mC": m.peak_mC, "mdm": m.mdm, "measured_mdm": m.measured_mdm,
                "gap_mdm": m.gap_mdm, "gap_minutes": m.gap_s // 60, "spells": m.spells,
            } for m in self.legs.values()],
            "claims": [asdict(c) for c in self.claims],
        }


def _dev(temp: int, lo: int, hi: int) -> int:
    return max(temp - hi, lo - temp, 0)


def _extreme(cur: int | None, v: int, lo: int, hi: int) -> int:
    """The more extreme reading: furthest outside the range (cold counts as much as warm);
    inside the range, the furthest from its middle."""
    if cur is None:
        return v
    mid2 = lo + hi
    key = lambda t: (_dev(t, lo, hi), abs(2 * t - mid2))   # noqa: E731
    return v if key(v) > key(cur) else cur


def _round_half_up(num: int, den: int) -> int:
    return (num + den // 2) // den


def _pieces(readings: list[tuple[int, int]], w0: int, w1: int, interval: int):
    """Time-ordered pieces inside [w0, w1): (t0, t1, kind, temp_or_None, last_dev_or_None)."""
    raw = []
    rs = sorted(readings)                      # verified chains: ts never goes backwards
    if not rs or rs[0][0] > w0:
        raw.append((w0, rs[0][0] if rs else w1, "gap", None))
    for i, (t, v) in enumerate(rs):
        nxt = rs[i + 1][0] if i + 1 < len(rs) else max(w1, t)
        end = min(nxt, t + interval)
        raw.append((t, end, "reading", v))
        if nxt > end:
            raw.append((end, nxt, "gap", None))
    out = []
    for t0, t1, kind, v in raw:
        a, b = max(t0, w0), min(t1, w1)
        if b > a:
            out.append([a, b, kind, v])
    return out


def _leg_of(t: int, cuts: Cuts) -> str:
    if t < cuts.handover:
        return "exporter"
    if t < cuts.collection:
        return "carrier"
    return "importer"


def _split(piece, cuts: Cuts):
    a, b, kind, v = piece
    edges = [a] + [c for c in (cuts.handover, cuts.collection) if a < c < b] + [b]
    return [(x, y, kind, v, _leg_of(x, cuts)) for x, y in zip(edges, edges[1:])]


def _device_legs(series: DeviceSeries, cuts: Cuts, body: dict, bearer: dict) -> dict:
    lo, hi = body["range_mC"]["min"], body["range_mC"]["max"]
    interval, tol = body["interval_s"], body["tolerance_s"]
    max_gap = body["gap_rule"]["max_gap_s"]
    bounds = {"exporter": (cuts.dispatch, cuts.handover),
              "carrier": (cuts.handover, cuts.collection),
              "importer": (cuts.collection, cuts.delivery)}
    legs = {leg: LegMetrics(leg, *bounds[leg], bearer[leg], series.device_id) for leg in LEGS}
    meas = {leg: 0 for leg in LEGS}           # mC * s

    pieces = _pieces(series.readings, cuts.dispatch, cuts.delivery, interval)

    # Peaks per leg (all readings in the leg, counted or not: a fact for the explanation).
    for a, b, kind, v in pieces:
        if kind == "reading":
            for x, y, _, _, leg in _split([a, b, kind, v], cuts):
                legs[leg].peak_mC = _extreme(legs[leg].peak_mC, v, lo, hi)

    # Gap rule candidates: long silences with their assumed deviation. They are charged in
    # compute(), only where NO logger has readings (a silent logger never outweighs a working one).
    gaps: list[tuple[int, int, int]] = []
    last_dev = None
    for a, b, kind, v in pieces:
        if kind == "reading":
            last_dev = _dev(v, lo, hi)
            continue
        if b - a > max_gap:
            gaps.append((a, b, last_dev if last_dev else GAP_DEFAULT_DEV_MC))

    # Spells: out-of-range reading pieces, joined across short (uncounted) gaps.
    spells: list[list] = []
    cur: list | None = None
    for a, b, kind, v in pieces:
        if kind == "gap":
            if b - a > max_gap and cur:
                spells.append(cur)
                cur = None
            continue
        if _dev(v, lo, hi) > 0:
            cur = (cur or []) + [(a, b, v)]
        elif cur:
            spells.append(cur)
            cur = None
    if cur:
        spells.append(cur)

    for sp in spells:
        start, end = sp[0][0], sp[-1][1]
        counted = end - start >= tol
        sp_legs: list[str] = []
        per_leg: dict[str, list[int]] = {}
        for a, b, v in sp:
            for x, y, _, _, leg in _split([a, b, "reading", v], cuts):
                if leg not in sp_legs:
                    sp_legs.append(leg)
                agg = per_leg.setdefault(leg, [0, 0, v, x, y])     # seconds, mC*s, peak, t0, t1
                agg[0] += y - x
                agg[1] += _dev(v, lo, hi) * (y - x)
                agg[2] = _extreme(agg[2], v, lo, hi)
                agg[4] = y
                if counted:
                    legs[leg].counted_s += y - x
                    meas[leg] += _dev(v, lo, hi) * (y - x)
        for leg, (secs, mcs, peak, t0, t1) in per_leg.items():
            legs[leg].spells.append({
                "start_ts": t0, "end_ts": t1, "seconds": secs, "peak_mC": peak,
                "mdm": mcs // 60, "counted": counted,
                "spell_start_ts": start, "spell_end_ts": end, "spell_seconds": end - start,
            })
    for leg in LEGS:
        legs[leg].measured_mdm = meas[leg] // 60
    return legs, gaps


def _uncovered(gap_sets: list[list[tuple[int, int, int]]], max_gap: int):
    """Stretches silent on EVERY logger (intersection), at the worse assumed deviation."""
    common = gap_sets[0]
    for other in gap_sets[1:]:
        nxt = []
        for a, b, d1 in common:
            for c, e, d2 in other:
                x, y = max(a, c), min(b, e)
                if y > x:
                    nxt.append((x, y, max(d1, d2)))
        common = nxt
    return [g for g in common if g[1] - g[0] > max_gap]


def tier_for(tiers: list[dict[str, int]], mdm: int) -> int:
    """Highest tier whose from_mdm <= mdm (lower-inclusive)."""
    return max(i for i, t in enumerate(tiers) if t["from_mdm"] <= mdm)


def compute(body: dict[str, Any], devices: list[DeviceSeries], cuts: Cuts,
            delivery_server_ts: int) -> Result:
    problems = terms_mod.validate(body)
    if problems:
        raise RulesError("terms invalid: " + "; ".join(problems))
    if not cuts.dispatch < cuts.handover < cuts.collection < cuts.delivery:
        raise RulesError("scan times must be dispatch < handover < collection < delivery")
    if not devices:
        raise RulesError("no verified logger series")

    bearer = body["leg_bearer"]
    per_device = [_device_legs(d, cuts, body, bearer) for d in devices]
    legs: dict[str, LegMetrics] = {}
    for leg in LEGS:       # two_logger_rule "worse": the higher MEASURED excursion per leg
        legs[leg] = max((pd[leg] for pd, _ in per_device),
                        key=lambda m: (m.measured_mdm, m.counted_s, m.device_id or ""))
    gapx = {leg: 0 for leg in LEGS}
    for a, b, dev in _uncovered([g for _, g in per_device], body["gap_rule"]["max_gap_s"]):
        for x, y, _, _, leg in _split([a, b, "gap", None], cuts):
            gapx[leg] += dev * (y - x)
            legs[leg].gap_s += y - x
    for leg in LEGS:
        legs[leg].gap_mdm = gapx[leg] // 60

    exporter_mdm = sum(m.mdm for m in legs.values() if m.bearer == "exporter")
    tier_index = tier_for(body["tiers"], exporter_mdm)
    pct = min(body["tiers"][tier_index]["pct_bp"], body["cap_bp"])

    goods = body["goods_value_minor"]
    deposit = _round_half_up(goods * body["deposit_pct_bp"], 10_000)
    discount = _round_half_up(goods * pct, 10_000)
    balance = goods - deposit - discount
    reasons = []
    if balance < 0:
        reasons.append("deposit exceeds the adjusted total: manual review, no automatic refund")
        balance = 0

    claims = []
    code = body["incoterm"]["code"]
    carrier = legs["carrier"]
    if carrier.measured_mdm > 0:
        claims.append(Claim(leg="carrier", bearer=carrier.bearer,
                            against=terms_mod.CLAIM_AGAINST.get(code, "airline"),
                            measured_mdm=carrier.measured_mdm,
                            counted_minutes=carrier.counted_s // 60, peak_mC=carrier.peak_mC,
                            deadline_ts=delivery_server_ts + CLAIM_WINDOW_S))

    input_hash = canonical_hash({
        "rules_version": RULES_VERSION, "terms": body, "cuts": asdict(cuts),
        "delivery_server_ts": delivery_server_ts,
        "devices": [{"device_id": d.device_id, "readings": [list(r) for r in d.readings]}
                    for d in sorted(devices, key=lambda d: d.device_id)],
    })
    return Result(legs=legs, exporter_mdm=exporter_mdm, tier_index=tier_index, pct_bp=pct,
                  goods_value_minor=goods, deposit_minor=deposit, discount_minor=discount,
                  balance_minor=balance, currency=body["currency"], claims=claims,
                  needs_manual_review=bool(reasons), reasons=reasons, input_hash=input_hash)
