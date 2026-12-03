"""Step 4: verifier core (HANDOFF 8.4). Pure function, no database.

Acceptance: clean scenario -> pass; each tamper case -> fail / review as section 8.4.
"""

import dataclasses
import json

import pytest

from app.canonical import canonical, sha256_hex
from app.verifier.core import CHECKS, Config, verify
from evidence_kit import chain_from, device, gen, inputs, rows_of, scans_of
from logger_sim.device import Logger

T0 = 1_760_000_000 - 1_760_000_000 % 300       # a fixed past time on the 5-minute grid


@pytest.fixture
def lg(tmp_path):
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    return lg


@pytest.fixture
def lg2(tmp_path):
    lg = Logger("lg-0008", base=tmp_path)
    lg.init()
    return lg


def codes(report, severity=None):
    return {(f.check, f.severity) for f in report.findings
            if severity is None or f.severity == severity}


def simple_trip(n_readings=60, temps=None, step=300, cps=(0, 10, 40, None)):
    """Readings every `step` s; checkpoints placed after reading index i (None = last)."""
    temps = temps or [2500 + (i % 5) * 40 for i in range(n_readings)]
    ev = []
    marks = {(len(temps) - 1 if c is None else c): k
             for c, k in zip(cps, ("dispatch", "handover", "collection", "delivery"))}
    for i, t in enumerate(temps):
        ev.append((T0 + i * step, "reading", t))
        if i in marks:
            ev.append((T0 + i * step, "checkpoint", marks[i]))
    return ev


# --- clean ---------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["clean", "case_a", "case_b", "case_c"])
def test_untampered_scenarios_pass(lg, name):
    """An excursion is a pricing fact, not a verification problem."""
    envs = gen(lg, name)
    r = verify(inputs(lg, envs))
    assert r.verdict == "pass", r.findings
    assert r.final is True
    assert r.gaps == []
    assert all(v in ("pass", "n/a") for v in r.checks.values())
    assert r.checks["two_logger"] == "n/a"
    assert r.window["source"] == "scans"
    assert set(r.checks) == set(CHECKS)


def test_report_is_reproducible(lg):
    envs = gen(lg, "clean")
    a, b = verify(inputs(lg, envs)), verify(inputs(lg, envs))
    assert a.input_hash == b.input_hash and a.as_dict() == b.as_dict()
    rows = rows_of(envs)
    c = verify(inputs(lg, envs, rows=rows[:-1]))
    assert c.input_hash != a.input_hash
    json.dumps(a.as_dict())            # serialisable for storage


def test_preview_before_delivery_is_pending(lg):
    envs = gen(lg, "clean")
    r = verify(inputs(lg, envs, delivered=False, scans=[]))
    assert r.verdict == "pending" and r.final is False
    assert r.checks["checkpoints"] == "pending"
    assert r.checks["signature"] == "pass" and r.checks["chain"] == "pass"


def test_no_logger_paired(lg):
    assert verify(inputs(lg, [], devices=[], scans=[])).verdict == "fail"
    assert verify(inputs(lg, [], devices=[], scans=[], delivered=False)).verdict == "pending"


# --- HARD FAIL cases -----------------------------------------------------------------------

def test_edited_reading_fails_signature(lg):
    """The 'tampered' scenario: warm readings edited down after signing, without the key."""
    envs = gen(lg, "tampered")
    r = verify(inputs(lg, envs))
    assert r.verdict == "fail"
    assert ("signature", "fail") in codes(r)
    edited = sorted(x.seq for x in rows_of(envs) if x.temp_mc == 3500 and x.type == "reading")
    bad = sorted({f.seq for f in r.findings if f.check == "signature"})
    assert len(edited) == 2 and bad == edited


def test_db_column_edit_caught_against_signed_bytes(lg):
    """An insider edits the readings column the charts use, leaving the signed bytes."""
    envs = gen(lg, "case_a")
    rows = rows_of(envs)
    hot = next(r for r in rows if r.type == "reading" and r.temp_mc > 6000)
    rows[rows.index(hot)] = dataclasses.replace(hot, temp_mc=3000)
    r = verify(inputs(lg, envs, rows=rows))
    assert r.verdict == "fail"
    assert ("stored_copy", "fail") in codes(r)


def test_db_bytes_and_column_edit_caught_by_signature(lg):
    envs = gen(lg, "case_a")
    rows = rows_of(envs)
    i = next(i for i, r in enumerate(rows) if r.type == "reading" and r.temp_mc > 6000)
    env = json.loads(rows[i].raw_bytes)
    env["record"]["temp_mC"] = 3000
    rows[i] = dataclasses.replace(rows[i], temp_mc=3000, raw_bytes=canonical(env))
    r = verify(inputs(lg, envs, rows=rows))
    assert ("signature", "fail") in codes(r) and r.verdict == "fail"


def test_deleted_rows_caught_by_ledger(lg):
    """Records the ledger says were accepted at ingest have disappeared from storage."""
    envs = gen(lg, "case_a")
    rows = rows_of(envs)
    ledger = [{"seqs": [r.seq for r in rows],
               "hashes_sha256": sha256_hex("\n".join(r.hash for r in rows).encode())}]
    assert verify(inputs(lg, envs, ledger=ledger)).verdict == "pass"
    kept = [r for r in rows if not 12 <= r.seq <= 20]
    r = verify(inputs(lg, envs, rows=kept, ledger=ledger))
    assert r.verdict == "fail"
    assert ("stored_copy", "fail") in codes(r)


def test_replayed_chain_from_another_shipment(lg):
    envs = gen(lg, "clean", shipment_id="shp_other")
    r = verify(inputs(lg, envs, shipment_id="shp_demo"))
    assert r.verdict == "fail"
    assert ("chain", "fail") in codes(r)
    assert any("genesis" in f.detail or "record is for" in f.detail for f in r.findings)


def test_chain_signed_by_another_key(lg, lg2):
    envs = gen(lg2, "clean")                          # signed by lg-0008's key ...
    for e in envs:                                    # ... but claims to be lg-0007
        e["record"]["device_id"] = "lg-0007"
    r = verify(inputs(lg, envs, scans=scans_of(envs, "lg-0007")))
    assert r.verdict == "fail" and ("signature", "fail") in codes(r)


@pytest.mark.parametrize("status, text", [("revoked", "revoked"), (None, "not registered")])
def test_revoked_or_unknown_device(lg, status, text):
    envs = gen(lg, "clean")
    r = verify(inputs(lg, envs, status=status))
    assert r.verdict == "fail"
    assert any(f.check == "device" and text in f.detail for f in r.findings)


def test_equivocation_fails(lg):
    envs = gen(lg, "clean")
    r = verify(inputs(lg, envs, conflicts=[14]))
    assert r.verdict == "fail" and ("chain", "fail") in codes(r)


def test_deleted_checkpoint_record_fails(lg):
    envs = gen(lg, "clean")
    rows = [r for r in rows_of(envs) if r.challenge_code != "OFFLINE-HANDOVER"]
    r = verify(inputs(lg, envs, rows=rows))
    assert r.verdict == "fail"
    assert any(f.check == "checkpoints" and "handover" in f.detail for f in r.findings)


def test_tail_truncation_fails_on_missing_delivery_head(lg):
    """Cutting the end of a chain leaves a valid prefix: the four-heads rule catches it."""
    envs = gen(lg, "clean")
    rows = rows_of(envs)
    cut = next(r.seq for r in rows if r.challenge_code == "OFFLINE-COLLECTION")
    r = verify(inputs(lg, envs, rows=[x for x in rows if x.seq <= cut]))
    assert r.verdict == "fail"
    assert any(f.check == "checkpoints" and "delivery" in f.detail for f in r.findings)


def test_missing_scan_after_delivery_fails(lg):
    envs = gen(lg, "clean")
    scans = [s for s in scans_of(envs, "lg-0007") if s.kind != "collection"]
    r = verify(inputs(lg, envs, scans=scans))
    assert r.verdict == "fail"
    assert any("no collection scan" in f.detail for f in r.findings)


@pytest.mark.parametrize("field, value, text", [
    ("chain_head", "0" * 64, "head does not match"),
    ("challenge_code", "K7Q2", "code in the chain differs"),
    ("logger_ts", 1, "logger time differs"),
    ("chain_seq", 99_999, "not in the uploaded chain"),
])
def test_scan_must_match_its_chain_record(lg, field, value, text):
    envs = gen(lg, "clean")
    scans = scans_of(envs, "lg-0007")
    scans[1] = dataclasses.replace(scans[1], **{field: value})
    r = verify(inputs(lg, envs, scans=scans))
    assert r.verdict == "fail"
    assert any(text in f.detail for f in r.findings), r.findings


def test_scan_from_unpaired_logger(lg):
    envs = gen(lg, "clean")
    scans = scans_of(envs, "lg-0007")
    scans[0] = dataclasses.replace(scans[0], device_id="lg-9999")
    r = verify(inputs(lg, envs, scans=scans))
    assert any("not paired" in f.detail for f in r.findings) and r.verdict == "fail"


def test_scans_out_of_order_fail(lg):
    envs = gen(lg, "clean")
    scans = scans_of(envs, "lg-0007")
    h, c = scans[1], scans[2]
    scans[1] = dataclasses.replace(h, server_ts=c.server_ts + 60)     # handover after collection
    r = verify(inputs(lg, envs, scans=scans))
    assert r.verdict == "fail" and ("checkpoint_order", "fail") in codes(r)


def test_ts_backwards_is_review(lg):
    from app import chain as ch
    envs = chain_from(lg, "shp_demo", simple_trip())
    # Rebuild the chain with one record's clock stepped back, re-signed and re-linked properly.
    k = 20
    out, prev = [], None
    for e in envs:
        rec = dict(e["record"])
        if prev is not None:
            rec["prev_hash"] = prev
        if rec["seq"] == k:
            rec["ts"] -= 400
        new = ch.seal(rec, lg._key())
        out.append(new)
        prev = new["hash"]
    r = verify(inputs(lg, out))
    assert ("clock", "review") in codes(r)
    assert r.verdict == "review"


# --- REVIEW cases --------------------------------------------------------------------------

def test_checkpoint_clock_drift_is_review(lg):
    envs = gen(lg, "clean")
    r = verify(inputs(lg, envs, scans=scans_of(envs, "lg-0007", server_lag_s=1200)))
    assert r.verdict == "review" and ("clock", "review") in codes(r)
    assert verify(inputs(lg, envs, scans=scans_of(envs, "lg-0007", server_lag_s=590))).verdict \
        == "pass"


def test_record_from_the_future_is_review(lg):
    envs = gen(lg, "clean")
    r = verify(inputs(lg, envs, rows=rows_of(envs, received_lag_s=-3600)))
    assert r.verdict == "review" and ("clock", "review") in codes(r)


def test_jump_over_2c_in_5_min_is_review(lg):
    temps = [2500] * 20 + [4800] + [4700] * 39             # +2.3 C in one interval
    temps = [t + (i % 3) * 30 for i, t in enumerate(temps)]
    r = verify(inputs(lg, chain_from(lg, "shp_demo", simple_trip(temps=temps))))
    assert r.verdict == "review" and ("rate_of_change", "review") in codes(r)


def test_1_9c_step_is_fine(lg):
    temps = [2500 + (i % 3) * 30 for i in range(20)] + [4400 + (i % 3) * 30 for i in range(40)]
    r = verify(inputs(lg, chain_from(lg, "shp_demo", simple_trip(temps=temps))))
    assert ("rate_of_change", "review") not in codes(r)


def test_flatline_over_3h_is_review(lg):
    temps = [2500 + (i % 4) * 50 for i in range(20)] + [2600] * 40       # 39 x 5 min = 3h15
    r = verify(inputs(lg, chain_from(lg, "shp_demo", simple_trip(temps=temps))))
    assert r.verdict == "review" and ("flatline", "review") in codes(r)
    temps = [2500 + (i % 4) * 50 for i in range(30)] + [2600] * 30       # 2h25: fine
    assert verify(inputs(lg, chain_from(lg, "shp_demo", simple_trip(temps=temps)))).verdict \
        == "pass"


def test_zero_variance_is_review(lg):
    r = verify(inputs(lg, chain_from(lg, "shp_demo", simple_trip(n_readings=20, cps=(0, 5, 12, None),
                                                                  temps=[2500] * 20))))
    assert any("zero variance" in f.detail for f in r.findings) and r.verdict == "review"


def test_readings_too_close_together_is_review(lg):
    ev = simple_trip()
    ev.insert(30, (ev[29][0] + 60, "reading", 2550))      # an extra reading 60 s later
    r = verify(inputs(lg, chain_from(lg, "shp_demo", ev)))
    assert ("interval", "review") in codes(r) and r.verdict == "review"


def test_two_loggers_agree(lg, lg2):
    a = gen(lg, "clean")
    b = gen(lg2, "clean", mutate=lambda sc: sc.update(seed=7))
    r = verify(inputs(lg, a, devices=[device(lg, a), device(lg2, b, position="top")]))
    assert r.verdict == "pass", r.findings
    assert r.checks["two_logger"] == "pass"


def test_two_loggers_disagree_is_review(lg, lg2):
    a = gen(lg, "clean")
    b = gen(lg2, "case_a")                 # same trip, but this one saw a 95-minute warm spell
    r = verify(inputs(lg, a, devices=[device(lg, a), device(lg2, b, position="top")]))
    assert r.verdict == "review" and ("two_logger", "review") in codes(r)


# --- GAP rule (verdict unchanged, gaps handed to the rules engine) -------------------------

def test_battery_gap_goes_to_gap_rule(lg):
    envs = gen(lg, "clean")
    rows = rows_of(envs)
    hand = next(r for r in rows if r.challenge_code == "OFFLINE-HANDOVER")
    # Logger silent for 2 h after handover: build by dropping those readings from the chain
    # *before* signing (a real gap), via an explicit event list.
    ev = []
    for r in rows:
        if r.type == "reading" and hand.ts < r.ts <= hand.ts + 7200:
            continue
        ev.append((r.ts, r.type, r.temp_mc if r.type == "reading"
                   else r.challenge_code.removeprefix("OFFLINE-").lower()))
    envs2 = chain_from(lg, "shp_demo", ev)
    rep = verify(inputs(lg, envs2))
    assert rep.verdict == "pass"
    assert ("interval", "gap") in codes(rep) and ("coverage", "gap") in codes(rep)
    assert len(rep.gaps) == 1 and rep.gaps[0]["seconds"] == 7200 + 300
    assert rep.checks["coverage"] == "gap"


def test_records_never_uploaded_are_a_gap_not_a_fail(lg):
    """Missing middle records with no ledger entry: the gap rule, not a hard fail (8.4)."""
    envs = gen(lg, "clean")
    rows = [r for r in rows_of(envs) if not (40 <= r.seq <= 45)]
    rep = verify(inputs(lg, envs, rows=rows))
    assert rep.verdict == "pass"
    assert ("sequence", "gap") in codes(rep)
    assert ("chain", "fail") not in codes(rep)


def test_rejected_uploads_are_a_notice_only(lg):
    envs = gen(lg, "clean")
    rep = verify(inputs(lg, envs, rejected_uploads=2))
    assert rep.verdict == "pass"
    assert any(f.severity == "notice" and "refused" in f.detail for f in rep.findings)


def test_config_from_terms():
    c = Config.from_terms({"interval_s": 600, "gap_rule": {"max_gap_s": 1800},
                           "verifier": {"flatline_s": 7200, "bogus": 1, "rate_limit_mC": True}})
    assert (c.interval_s, c.max_gap_s, c.flatline_s, c.rate_limit_mC) == (600, 1800, 7200, 2000)
    assert Config.from_terms(None) == Config()



def test_withheld_log_cannot_pass(lg):
    """Uploading only the scans and a few readings must not slip through as 'just gaps'."""
    envs = gen(lg, "case_a")
    rows = rows_of(envs)
    kept = [r for r in rows if r.type == "checkpoint" or r.seq < 12]
    rep = verify(inputs(lg, envs, rows=kept))
    assert rep.verdict == "review" and ("coverage", "review") in codes(rep)
    only_scans = [r for r in rows if r.type == "checkpoint"]
    rep = verify(inputs(lg, envs, rows=only_scans))
    assert rep.verdict == "review"


def test_broken_ledger_fails(lg):
    envs = gen(lg, "clean")
    inp = inputs(lg, envs)
    inp.ledger_intact = False
    assert verify(inp).verdict == "fail"


@pytest.mark.parametrize("bad", [0, -300, True, "300"])
def test_bad_interval_in_terms_ignored(bad):
    assert Config.from_terms({"interval_s": bad}).interval_s == 300


def test_two_scans_at_the_same_logger_second_fail(lg):
    envs = gen(lg, "clean")
    scans = scans_of(envs, "lg-0007")
    scans[1] = dataclasses.replace(scans[1], logger_ts=scans[0].logger_ts)
    r = verify(inputs(lg, envs, scans=scans))
    assert r.verdict == "fail" and ("checkpoint_order", "fail") in codes(r)


@pytest.mark.parametrize("result, verdict", [("pass", "pass"), ("flag", "review"),
                                             ("fail", "review")])
def test_scan_safeguards_force_manual_review(lg, result, verdict):
    """Rule 31 / G14: a flagged or failed scan safeguard can never let a shipment auto-verify."""
    envs = gen(lg, "clean")
    inp = inputs(lg, envs)
    inp.guardrails = [{"guardrail": "G6", "result": result, "kind": "handover",
                       "checkpoint_id": "chk_h", "why": "S7: 197 km in 12 min"}]
    r = verify(inp)
    assert r.verdict == verdict
    if result != "pass":
        assert r.checks["scan_guards"] == "review"
        assert any("Handover scan: G6 location" in f.detail for f in r.findings)
    assert verify(inputs(lg, envs)).input_hash != r.input_hash     # safeguards are hashed in
