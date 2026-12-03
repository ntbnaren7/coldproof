"""Step 5: rules engine (HANDOFF 10.2, 10.3, 18.1). Pure, no database.

Acceptance: worked example exact ($640 / $4,960); FCA carrier leg -> $5,600 + claim for the
importer; DAP -> adjustment and claim for the exporter; spell crossing handover split at the
scan; tiers lower-inclusive; spell shorter than tolerance ignored; importer leg recorded only.
"""

import pytest

from app.canonical import canonical
from app.rules import terms as T
from app.rules.engine import Cuts, DeviceSeries, RulesError, compute, tier_for
from logger_sim import scenario
from evidence_kit import SCEN

H0 = 1_760_000_000 - 1_760_000_000 % 3600       # a fixed past hour
M = 60


def from_scenario(name: str, **terms_over):
    sc = scenario.load(SCEN / f"{name}.yaml")
    tl = scenario.build(sc)
    cuts = Cuts(**{k: t for t, k in tl.checkpoints})
    body = T.worked_example(**terms_over)
    return compute(body, [DeviceSeries("lg-0007", tl.readings)], cuts, cuts.delivery + 120), cuts


def trip(temps_by_minute: dict[int, int], *, minutes=600, base=2500, step=5):
    """Readings every `step` min for `minutes`; temps_by_minute overrides (minute -> temp_mC)."""
    return [(H0 + m * M, temps_by_minute.get(m, base + (m // step % 3) * 50))
            for m in range(0, minutes + 1, step)]


CUTS = Cuts(dispatch=H0, handover=H0 + 120 * M, collection=H0 + 480 * M, delivery=H0 + 600 * M)


def run(readings, cuts=CUTS, **over):
    return compute(T.worked_example(**over), [DeviceSeries("lg-0007", readings)], cuts,
                   cuts.delivery + 60)


def spell(start_min, n, temp=6000, step=5):
    return {start_min + i * step: temp for i in range(n)}


# --- 10.3 worked example -----------------------------------------------------------------------

def test_worked_example_exporter_leg():
    r, _ = from_scenario("case_a")
    leg = r.legs["exporter"]
    assert leg.counted_s == 95 * M
    assert leg.measured_mdm == 199_500 and leg.gap_mdm == 0
    assert leg.peak_mC == 6300
    assert (r.tier_index, r.pct_bp) == (2, 800)
    assert r.deposit_minor == 240_000
    assert r.discount_minor == 64_000                    # $640
    assert r.balance_minor == 496_000                    # $4,960
    assert r.claims == [] and not r.needs_manual_review
    assert r.legs["carrier"].mdm == r.legs["importer"].mdm == 0


def test_same_spell_carrier_leg_fca_claim_for_importer():
    r, cuts = from_scenario("case_b")
    assert r.legs["carrier"].measured_mdm == 199_500
    assert r.legs["carrier"].bearer == "importer"
    assert r.exporter_mdm == 0 and r.discount_minor == 0
    assert r.goods_value_minor - r.deposit_minor == 560_000 == r.balance_minor   # $5,600
    [c] = r.claims
    assert (c.leg, c.bearer, c.against, c.measured_mdm) == ("carrier", "importer", "airline",
                                                            199_500)
    assert c.counted_minutes == 95 and c.peak_mC == 6300
    assert c.deadline_ts == cuts.delivery + 120 + 14 * 86_400


def test_same_spell_carrier_leg_dap_adjustment_and_claim_for_exporter():
    r, _ = from_scenario("case_b", incoterm={"code": "DAP", "place": "Dubai, Al Quoz"},
                         leg_bearer=T.default_leg_bearer("DAP"))
    assert r.discount_minor == 64_000 and r.balance_minor == 496_000
    [c] = r.claims
    assert c.bearer == "exporter" and c.against == "airline"


def test_cip_claim_goes_to_the_insurer():
    r, _ = from_scenario("case_b", incoterm={"code": "CIP", "place": "DXB"},
                         leg_bearer=T.default_leg_bearer("CIP"))
    assert r.claims[0].against == "insurer" and r.claims[0].bearer == "importer"


def test_importer_leg_recorded_only():
    r, _ = from_scenario("case_c")
    assert r.legs["importer"].measured_mdm == 199_500
    assert r.discount_minor == 0 and r.balance_minor == 560_000 and r.claims == []


def test_clean_log_no_adjustment_no_claim():
    r, _ = from_scenario("clean")
    assert all(m.mdm == 0 and m.counted_s == 0 for m in r.legs.values())
    assert (r.tier_index, r.discount_minor, r.balance_minor) == (0, 0, 560_000)


def test_guarantee_whole_trip_prices_every_leg():
    r, _ = from_scenario("case_c", guarantee_whole_trip=True,
                         leg_bearer=T.default_leg_bearer("FCA", True))
    assert r.discount_minor == 64_000


# --- leg split, tolerance, tiers ---------------------------------------------------------------

def test_spell_crossing_handover_is_split_at_the_scan():
    r = run(trip(spell(100, 8)))               # 100..135 min, handover at 120
    ex, ca = r.legs["exporter"], r.legs["carrier"]
    assert ex.counted_s == 20 * M and ca.counted_s == 20 * M
    assert ex.measured_mdm == 2000 * 20 * M // 60 and ca.measured_mdm == 2000 * 20 * M // 60
    assert ex.spells[0]["spell_seconds"] == ca.spells[0]["spell_seconds"] == 40 * M
    assert r.claims and r.claims[0].measured_mdm == ca.measured_mdm


@pytest.mark.parametrize("n, counted", [(2, False), (3, True), (4, True)])
def test_tolerance_whole_spell_at_least_tolerance_counts(n, counted):
    """Tolerance 15 min: a 10-min spell is ignored, exactly 15 min counts in full."""
    r = run(trip(spell(200, n)))
    assert (r.legs["carrier"].counted_s == n * 5 * M) is counted
    assert (r.legs["carrier"].measured_mdm > 0) is counted
    assert r.legs["carrier"].spells[0]["counted"] is counted


def test_short_spell_split_by_handover_still_judged_whole():
    """10 + 10 minutes either side of handover = one 20-minute excursion: counted."""
    r = run(trip(spell(110, 4)))               # 110..130, handover 120
    assert r.legs["exporter"].counted_s == 10 * M and r.legs["carrier"].counted_s == 10 * M


@pytest.mark.parametrize("mdm, tier", [(0, 0), (59_999, 0), (60_000, 1), (179_999, 1),
                                       (180_000, 2), (480_000, 3), (1_199_999, 3),
                                       (1_200_000, 4), (10**9, 4)])
def test_tiers_are_lower_inclusive(mdm, tier):
    assert tier_for(T.worked_example()["tiers"], mdm) == tier


def test_exactly_60_degree_minutes_end_to_end_is_tier_1():
    r = run(trip(spell(20, 12, temp=5000)))    # 60 min at 1.0 C over = 60,000 mdm
    assert r.exporter_mdm == 60_000 and (r.tier_index, r.pct_bp) == (1, 300)
    assert r.discount_minor == 24_000


def test_readings_outside_dispatch_delivery_ignored():
    cuts = Cuts(dispatch=H0 + 60 * M, handover=H0 + 120 * M, collection=H0 + 480 * M,
                delivery=H0 + 540 * M)
    r = run(trip(spell(0, 10) | spell(550, 10)), cuts=cuts)   # warm only before/after the trip
    assert all(m.mdm == 0 for m in r.legs.values())


def test_cold_excursion_counts_too():
    r = run(trip(spell(20, 6, temp=-1500)))    # 30 min at 1.5 C below 0
    assert r.legs["exporter"].measured_mdm == 1500 * 30
    assert r.legs["exporter"].counted_s == 30 * M


# --- gap rule ----------------------------------------------------------------------------------

def test_long_gap_after_in_range_counts_at_max_plus_4c():
    rs = [r for r in trip({}) if not (H0 + 30 * M < r[0] < H0 + 90 * M)]   # silent 30..90
    r = run(rs)
    ex = r.legs["exporter"]
    gap_s = 60 * M - 5 * M                     # the 30-min reading holds 5 min, rest is gap
    assert ex.gap_s == gap_s and ex.gap_mdm == 4000 * gap_s // 60
    assert ex.measured_mdm == 0
    assert r.exporter_mdm == ex.gap_mdm == 220_000 and r.tier_index == 2   # 220,000 -> 8%


def test_long_gap_after_warm_reading_uses_last_deviation():
    temps = spell(10, 4, temp=5500)            # 10..25 warm (1.5 C over), then silence
    rs = [r for r in trip(temps) if not (H0 + 25 * M < r[0] < H0 + 85 * M)]
    r = run(rs)
    ex = r.legs["exporter"]
    assert ex.gap_mdm == 1500 * (ex.gap_s) // 60


def test_gap_within_max_gap_adds_nothing():
    rs = [r for r in trip({}) if r[0] != H0 + 50 * M and r[0] != H0 + 55 * M]   # 15-min hole
    r = run(rs)
    assert all(m.gap_mdm == 0 for m in r.legs.values())


def test_carrier_gap_alone_never_opens_a_claim():
    rs = [r for r in trip({}) if not (H0 + 200 * M < r[0] < H0 + 300 * M)]
    r = run(rs)
    assert r.legs["carrier"].gap_mdm > 0 and r.claims == []
    assert r.discount_minor == 0               # FCA: carrier leg not the exporter's


def test_no_readings_at_all_is_one_big_gap():
    r = compute(T.worked_example(), [DeviceSeries("lg-0007", [])], CUTS, CUTS.delivery)
    assert r.legs["exporter"].gap_s == 120 * M
    assert r.exporter_mdm == 480_000 and r.tier_index == 3     # FCA: only the exporter leg priced


# --- two loggers, money edges, determinism ---------------------------------------------------

def test_two_loggers_worse_per_leg():
    a = trip(spell(20, 6))                      # exporter-leg spell on the core logger
    b = trip(spell(500, 6))                     # importer-leg spell on the top logger
    r = compute(T.worked_example(), [DeviceSeries("lg-a", a), DeviceSeries("lg-b", b)], CUTS,
                CUTS.delivery)
    assert r.legs["exporter"].device_id == "lg-a" and r.legs["exporter"].mdm > 0
    assert r.legs["importer"].device_id == "lg-b" and r.legs["importer"].mdm > 0


def test_deposit_larger_than_adjusted_total_goes_to_manual_review():
    r = run(trip(spell(10, 24, temp=9000)), deposit_pct_bp=9000)   # big spell, 90% deposit
    assert r.needs_manual_review and r.balance_minor == 0
    assert "manual review" in r.reasons[0]


def test_discount_rounds_half_up():
    r = run(trip(spell(20, 12, temp=5000)), goods_value_minor=150)   # 150 * 3% = 4.5
    assert r.discount_minor == 5


def test_result_is_deterministic_and_canonical():
    rs = trip(spell(100, 8))
    a, b = run(rs), run(rs)
    assert a.input_hash == b.input_hash and a.facts() == b.facts()
    canonical(a.facts())                        # integers only: hashable / signable
    assert run(rs[:-1]).input_hash != a.input_hash


def test_bad_inputs_refused():
    with pytest.raises(RulesError):
        run(trip({}), cuts=Cuts(H0, H0 + 10, H0 + 5, H0 + 20))
    with pytest.raises(RulesError):
        compute(T.worked_example(), [], CUTS, 0)
    with pytest.raises(RulesError, match="terms invalid"):
        run(trip({}), cap_bp=100)


# --- terms validation --------------------------------------------------------------------------

def test_worked_example_terms_valid():
    assert T.validate(T.worked_example()) == []
    for code in T.CARRIER_LEG_BEARER:
        assert T.validate(T.worked_example(incoterm={"code": code, "place": "x"},
                                           leg_bearer=T.default_leg_bearer(code))) == []


@pytest.mark.parametrize("over, text", [
    ({"leg_bearer": T.default_leg_bearer("DAP")}, "leg_bearer must be"),
    ({"incoterm": {"code": "EXW", "place": "x"}}, "incoterm.code"),
    ({"incoterm": {"code": "FOB", "place": "x"}}, "incoterm.code"),
    ({"range_mC": {"min": 0, "max": 4.0}}, "range_mC"),
    ({"range_mC": {"min": 4000, "max": 0}}, "range_mC"),
    ({"tiers": [{"from_mdm": 0, "pct_bp": 0}, {"from_mdm": 0, "pct_bp": 300}]}, "increasing"),
    ({"tiers": [{"from_mdm": 10, "pct_bp": 0}]}, "tiers[0].from_mdm"),
    ({"tiers": [{"from_mdm": 0, "pct_bp": 500}, {"from_mdm": 10, "pct_bp": 300}]}, "decrease"),
    ({"cap_bp": 1000}, "exceeds cap_bp"),
    ({"goods_value_minor": 0}, "goods_value_minor"),
    ({"goods_value_minor": True}, "goods_value_minor"),
    ({"currency": "USD"}, "currency"),
    ({"tolerance_s": -1}, "tolerance_s"),
    ({"surprise": 1}, "unknown fields"),
    ({"schema": "v0"}, "schema"),
])
def test_terms_validation_rejects(over, text):
    errs = T.validate(T.worked_example(**over))
    assert any(text in e for e in errs), errs


# --- review regressions ------------------------------------------------------------------------

def test_silent_logger_never_outweighs_a_working_one():
    """Logger A silent for 6 h on the carrier leg, logger B in range throughout: no penalty."""
    full = trip({})
    silent = [r for r in full if not (H0 + 150 * M < r[0] < H0 + 510 * M)]
    over = dict(incoterm={"code": "DAP", "place": "x"}, leg_bearer=T.default_leg_bearer("DAP"))
    r = compute(T.worked_example(**over), [DeviceSeries("lg-a", silent),
                                           DeviceSeries("lg-b", full)], CUTS, CUTS.delivery)
    assert all(m.gap_mdm == 0 for m in r.legs.values())
    assert r.discount_minor == 0
    alone = compute(T.worked_example(**over), [DeviceSeries("lg-a", silent)], CUTS, CUTS.delivery)
    assert alone.legs["carrier"].gap_mdm > 0               # alone, the gap rule still bites


def test_gap_charged_only_where_both_loggers_are_silent():
    a = [r for r in trip({}) if not (H0 + 150 * M < r[0] < H0 + 300 * M)]   # silent 150..300
    b = [r for r in trip({}) if not (H0 + 240 * M < r[0] < H0 + 400 * M)]   # silent 240..400
    r = compute(T.worked_example(), [DeviceSeries("lg-a", a), DeviceSeries("lg-b", b)], CUTS,
                CUTS.delivery)
    assert r.legs["carrier"].gap_s == (300 - 245) * M      # both silent 245..300 (> 15 min)


def test_measured_excursion_wins_the_claim_over_a_gappy_logger():
    a = [r for r in trip({}) if not (H0 + 150 * M < r[0] < H0 + 200 * M)]   # gap, no readings
    b = trip(spell(300, 4, temp=6000))                                      # real 20-min spell
    r = compute(T.worked_example(), [DeviceSeries("lg-a", a), DeviceSeries("lg-b", b)], CUTS,
                CUTS.delivery)
    assert r.legs["carrier"].device_id == "lg-b"
    assert r.claims and r.claims[0].measured_mdm == 2000 * 20


def test_cold_excursion_peak_is_the_coldest_reading():
    r = run(trip(spell(200, 6, temp=-5000)))
    assert r.legs["carrier"].peak_mC == -5000
    assert r.legs["carrier"].spells[0]["peak_mC"] == -5000
    assert r.claims[0].peak_mC == -5000


def test_terms_with_odd_incoterm_types_do_not_crash():
    for code in ([], {}, 5, None):
        assert T.validate(T.worked_example(incoterm={"code": code, "place": "x"}))
    assert T.validate(T.worked_example(verifier={"flatline_s": "x"}))
    assert T.validate(T.worked_example(verifier={"nope": 5}))
    assert T.validate(T.worked_example(verifier={"flatline_s": 7200})) == []
    assert T.validate(T.worked_example(product="x" * 65))
