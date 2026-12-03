"""Step 3: script logger chain (HANDOFF 17 step 2 acceptance).

The generated chain verifies offline with only the public key; changing one temperature,
deleting or reordering a record, or swapping shipment_id breaks verification.
No database needed.
"""

import copy
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app import chain, crypto
from logger_sim import scenario
from logger_sim.device import Logger, LoggerError

ROOT = Path(__file__).resolve().parent.parent
SCEN = ROOT / "logger_sim" / "scenarios"
CASES = ["clean", "case_a", "case_b", "case_c", "tampered"]


@pytest.fixture
def logger(tmp_path):
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    return lg


def generate(logger, name):
    sc = scenario.load(SCEN / f"{name}.yaml")
    return sc, scenario.run(sc, logger)


def verify(logger, envs, shipment_id="shp_demo", device_id="lg-0007", key=None):
    return chain.verify(envs, key or logger.public_key(), shipment_id=shipment_id,
                        device_id=device_id)


# --- crypto --------------------------------------------------------------------------------

def test_sign_verify_roundtrip():
    k = crypto.generate_private_key()
    sig = crypto.sign(k, b"hello")
    assert crypto.verify(crypto.public_pem(k), b"hello", sig)
    assert not crypto.verify(crypto.public_pem(k), b"hellp", sig)
    other = crypto.generate_private_key()
    assert not crypto.verify(crypto.public_pem(other), b"hello", sig)
    assert not crypto.verify(crypto.public_pem(k), b"hello", "not-base64!!")


def test_public_key_must_be_p256():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    ed = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    p384 = ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    for bad in (ed, p384, "garbage"):
        with pytest.raises(crypto.InvalidKey):
            crypto.load_public(bad)


# --- clean chains verify ---------------------------------------------------------------------

@pytest.mark.parametrize("name", ["clean", "case_a", "case_b", "case_c"])
def test_scenario_chain_verifies_offline(logger, name):
    _, envs = generate(logger, name)
    res = verify(logger, envs)
    assert res.ok, res.problems[:3]
    assert res.head == envs[-1]["hash"]
    assert envs[0]["record"]["prev_hash"] == chain.genesis_hash("shp_demo", "lg-0007")


def test_chain_file_roundtrip_verifies_from_disk(logger):
    generate(logger, "case_a")
    assert logger.verify("shp_demo").ok


def test_scenarios_are_deterministic(tmp_path):
    a, b = Logger("lg-a", base=tmp_path), Logger("lg-b", base=tmp_path)
    a.init(); b.init()
    sc = scenario.load(SCEN / "case_a.yaml")
    ra = [e["record"]["temp_mC"] for e in scenario.run(sc, a)]
    rb = [e["record"]["temp_mC"] for e in scenario.run(sc, b)]
    assert ra == rb


# --- tampering breaks verification ---------------------------------------------------------

def test_change_one_temperature(logger):
    _, envs = generate(logger, "case_a")
    t = copy.deepcopy(envs)
    t[40]["record"]["temp_mC"] -= 2000
    res = verify(logger, t)
    assert not res.ok
    assert {(p.seq, p.code) for p in res.problems} >= {(40, "bad_hash"), (40, "bad_signature"),
                                                       (41, "broken_link")}


def test_change_temperature_and_rehash_still_fails(logger):
    """Recomputing the hash is not enough: only the logger's key can produce the signature."""
    _, envs = generate(logger, "case_a")
    t = copy.deepcopy(envs)
    t[40]["record"]["temp_mC"] = 2500
    t[40]["hash"] = chain.record_hash(t[40]["record"])
    res = verify(logger, t)
    assert {p.code for p in res.problems if p.seq == 40} == {"bad_signature"}
    assert any(p.code == "broken_link" and p.seq == 41 for p in res.problems)


def test_attacker_resigns_whole_chain_with_own_key(logger, tmp_path):
    """A forged log signed with a different key fails against the registered public key."""
    sc = scenario.load(SCEN / "clean.yaml")
    forger = Logger("lg-0007", base=tmp_path / "forger")
    forger.init()
    forged = scenario.run(sc, forger)
    assert verify(forger, forged).ok                      # valid under the forger's own key
    res = verify(logger, forged)                          # ...but not under the registered one
    assert not res.ok and res.codes() == {"bad_signature"}
    assert len(res.problems) == len(forged)


def test_delete_a_record(logger):
    _, envs = generate(logger, "case_a")
    t = envs[:30] + envs[31:]
    res = verify(logger, t)
    assert {"seq_gap", "broken_link"} <= res.codes()


def test_reorder_two_records(logger):
    _, envs = generate(logger, "case_a")
    t = list(envs)
    t[20], t[21] = t[21], t[20]
    assert {"seq_backwards", "broken_link"} <= verify(logger, t).codes()


def test_duplicate_a_record(logger):
    _, envs = generate(logger, "case_a")
    t = envs[:10] + [envs[9]] + envs[10:]
    assert {"seq_repeat", "broken_link"} <= verify(logger, t).codes()


def test_replay_on_another_shipment(logger):
    """A clean log from one shipment presented as another's: genesis binding fails."""
    _, envs = generate(logger, "clean")
    res = verify(logger, envs, shipment_id="shp_other")
    assert {"genesis_mismatch", "wrong_shipment"} <= res.codes()


def test_swap_shipment_id_inside_records(logger):
    _, envs = generate(logger, "clean")
    t = copy.deepcopy(envs)
    for e in t:
        e["record"]["shipment_id"] = "shp_other"
    res = verify(logger, t, shipment_id="shp_other")
    assert {"genesis_mismatch", "bad_signature"} <= res.codes()


def test_presented_as_another_device(logger):
    _, envs = generate(logger, "clean")
    assert {"wrong_device", "genesis_mismatch"} <= verify(logger, envs, device_id="lg-9999").codes()


def test_drop_the_head_of_the_chain(logger):
    _, envs = generate(logger, "clean")
    assert "seq_gap" in verify(logger, envs[5:]).codes()


def test_tampered_scenario_fails(logger):
    _, envs = generate(logger, "tampered")
    res = verify(logger, envs)
    assert not res.ok
    # 23:15Z and 23:20Z are seq 14 and 15 (readings from 22:10Z, dispatch checkpoint at seq 5).
    assert {p.seq for p in res.problems if p.code == "bad_signature"} == {14, 15}
    assert {p.seq for p in res.problems if p.code == "broken_link"} == {15, 16}


def test_truncated_tail_verifies_but_loses_delivery_checkpoint(logger):
    """Cutting records off the END leaves a valid prefix. That is why the server verifier also
    requires all four checkpoint heads (step 4) and why heads are emailed to both parties (G11)."""
    _, envs = generate(logger, "clean")
    cut = [e for e in envs if e["record"]["challenge_code"] != "OFFLINE-DELIVERY"][:-5]
    assert verify(logger, cut).ok
    assert "OFFLINE-DELIVERY" not in {e["record"]["challenge_code"] for e in cut}


@pytest.mark.parametrize("mutate, code", [
    (lambda r: r.update(temp_mC=2.5), "bad_shape"),          # float
    (lambda r: r.update(extra=1), "bad_shape"),
    (lambda r: r.pop("ts"), "bad_shape"),
    (lambda r: r.update(type="debug"), "bad_shape"),
    (lambda r: r.update(temp_mC=900_000), "bad_shape"),
])
def test_malformed_records_reported(logger, mutate, code):
    _, envs = generate(logger, "clean")
    t = copy.deepcopy(envs)
    mutate(t[3]["record"])
    assert code in verify(logger, t).codes()


def test_empty_chain():
    k = crypto.generate_private_key()
    assert verify(None, [], key=crypto.public_pem(k)).codes() == {"empty"}


# --- device rules ------------------------------------------------------------------------

def test_private_key_is_owner_only(logger):
    assert stat.S_IMODE(os.stat(logger.key_path).st_mode) == 0o600


def test_init_refuses_to_overwrite_key(logger):
    with pytest.raises(LoggerError):
        logger.init()


def test_clock_cannot_go_backwards(logger):
    logger.start("shp_x")
    logger.read("shp_x", 2000, 1000)
    with pytest.raises(LoggerError):
        logger.read("shp_x", 2000, 999)


def test_checkpoint_needs_a_reading_and_carries_latest_temp(logger):
    logger.start("shp_x")
    with pytest.raises(LoggerError):
        logger.sign_challenge("shp_x", "CODE1", 1000)
    logger.read("shp_x", 2345, 1000)
    env = logger.sign_challenge("shp_x", "CODE1", 1010)
    assert env["record"]["type"] == "checkpoint" and env["record"]["temp_mC"] == 2345
    assert env["record"]["challenge_code"] == "CODE1"


@pytest.mark.parametrize("bad", ["../etc", ".hidden", "a/b", ""])
def test_path_traversal_ids_rejected(tmp_path, bad):
    with pytest.raises(LoggerError):
        Logger(bad, base=tmp_path)
    lg = Logger("lg-1", base=tmp_path)
    with pytest.raises(LoggerError):
        lg.chain_path(bad)


# --- scenario content matches the worked example (oracle for the rules engine) ---------------

LEGS = {"exporter": ("dispatch", "handover"), "carrier": ("handover", "collection"),
        "importer": ("collection", "delivery")}


@pytest.mark.parametrize("name", ["case_a", "case_b", "case_c"])
def test_excursion_matches_worked_example(name):
    sc = scenario.load(SCEN / f"{name}.yaml")
    tl = scenario.build(sc)
    cps = {k: t for t, k in tl.checkpoints}
    over = [(t, v) for t, v in tl.readings if v > sc["range_mC"]["max"]]
    exp = sc["expected"]
    lo, hi = (cps[k] for k in LEGS[exp["excursion_leg"]])
    assert all(lo <= t and t + sc["interval_s"] <= hi for t, _ in over), "spell must sit in its leg"
    assert len(over) * sc["interval_s"] // 60 == exp["counted_minutes"] == 95
    assert max(v for _, v in over) == exp["peak_mC"] == 6300
    mdm = sum((v - sc["range_mC"]["max"]) * sc["interval_s"] // 60 for _, v in over)
    assert mdm == exp["mdm"] == 199500                     # 199.5 degree-minutes -> tier 2


@pytest.mark.parametrize("name", CASES)
def test_scenarios_are_physically_plausible(name):
    """What the verifier's physics checks expect from a real insulated box (G9)."""
    sc = scenario.load(SCEN / f"{name}.yaml")
    tl = scenario.build(sc)
    temps = [v for _, v in tl.readings]
    assert max(abs(b - a) for a, b in zip(temps, temps[1:])) < 2000    # no >2 C jump in 5 min
    run = longest = 1
    for a, b in zip(temps, temps[1:]):
        run = run + 1 if a == b else 1
        longest = max(longest, run)
    assert longest * sc["interval_s"] < 3 * 3600                       # no 3 h flatline
    if name == "clean":
        assert all(0 <= v <= 4000 for v in temps)


def test_timeline_agrees_with_airline_events():
    """Handover/collection within 60 min of the mock RCS/DLV events (G7 will check this)."""
    from datetime import datetime
    ev = {e["code"]: int(datetime.fromisoformat(e["at"].replace("Z", "+00:00")).timestamp())
          for e in json.loads((ROOT / "seed" / "carrier_events.json").read_text())}
    for name in ["clean", "case_a", "case_b", "case_c"]:
        cps = {k: t for t, k in scenario.build(scenario.load(SCEN / f"{name}.yaml")).checkpoints}
        assert abs(cps["handover"] - ev["RCS"]) <= 3600
        assert abs(cps["collection"] - ev["DLV"]) <= 3600


# --- CLI end to end ----------------------------------------------------------------------

def _cli(tmp_path, *args):
    env = dict(os.environ, LOGGER_HOME=str(tmp_path), PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable, "-m", "logger_sim.logger", *args], cwd=ROOT,
                          capture_output=True, text=True, env=env)


def test_cli_flow(tmp_path):
    r = _cli(tmp_path, "init", "--device", "lg-cli")
    assert r.returncode == 0 and "BEGIN PUBLIC KEY" in r.stdout and "PRIVATE" not in r.stdout
    assert _cli(tmp_path, "start", "--device", "lg-cli", "--shipment", "shp_t").returncode == 0
    for i, t in enumerate([2500, 2600, 2700]):
        assert _cli(tmp_path, "read", "--device", "lg-cli", "--shipment", "shp_t",
                    "--temp-mc", str(t), "--ts", str(1000 + i * 300)).returncode == 0
    r = _cli(tmp_path, "sign-challenge", "--device", "lg-cli", "--shipment", "shp_t",
             "--code", "K7Q2", "--ts", "1700")
    out = json.loads(r.stdout)
    assert out["seq"] == 3 and out["record"]["challenge_code"] == "K7Q2"
    assert _cli(tmp_path, "verify", "--device", "lg-cli", "--shipment", "shp_t").returncode == 0
    assert _cli(tmp_path, "tamper", "--device", "lg-cli", "--shipment", "shp_t",
                "--seq", "1", "--temp-mc", "1000").returncode == 0
    r = _cli(tmp_path, "verify", "--device", "lg-cli", "--shipment", "shp_t")
    assert r.returncode == 1 and "bad_signature" in r.stdout


def test_cli_errors_are_clean(tmp_path):
    r = _cli(tmp_path, "read", "--device", "lg-none", "--shipment", "shp_t", "--temp-mc", "1")
    assert r.returncode == 2 and r.stderr.startswith("error:")


def test_cold_excursion_is_ramped_both_ways():
    """A freeze below range gets physical ramps too (no false >2 C / 5 min physics flag)."""
    sc = scenario.load(SCEN / "clean.yaml")
    sc["range_mC"] = {"min": -9000, "max": 4000}
    sc["excursions"] = [{"start": "2026-12-05T02:00:00Z", "values_mC": [-3000, -3500, -3000]}]
    temps = [v for _, v in scenario.build(sc).readings]
    assert max(abs(b - a) for a, b in zip(temps, temps[1:])) <= scenario.MAX_STEP_MC
    assert min(temps) == -3500


def test_cli_accepts_ts_zero(tmp_path):
    _cli(tmp_path, "init", "--device", "lg-z")
    _cli(tmp_path, "start", "--device", "lg-z", "--shipment", "shp_z")
    _cli(tmp_path, "read", "--device", "lg-z", "--shipment", "shp_z", "--temp-mc", "1", "--ts", "0")
    rec = Logger("lg-z", base=tmp_path).envelopes("shp_z")[0]["record"]
    assert rec["ts"] == 0


# --- security review fixes -----------------------------------------------------------------

def test_lone_surrogate_is_reported_not_crashing(logger):
    _, envs = generate(logger, "clean")
    t = copy.deepcopy(envs)
    t[2]["record"]["shipment_id"] = "\ud800"
    t[3]["sig"] = "\ud800"
    res = verify(logger, t)                       # must return, not raise
    assert "bad_shape" in res.codes() and "bad_signature" in res.codes()


@pytest.mark.parametrize("sid, did", [("a|b", "c"), ("a", "b|c"), ("shp\\..\\x", "lg")])
def test_ambiguous_or_unsafe_ids_rejected(sid, did):
    with pytest.raises(ValueError):
        chain.genesis_hash(sid, did)
    k = crypto.generate_private_key()
    res = chain.verify([{"record": {}}], crypto.public_pem(k), shipment_id=sid, device_id=did)
    assert not res.ok and "bad_shape" in res.codes()


def test_forced_reinit_keeps_key_private(logger):
    os.chmod(logger.key_path, 0o644)               # an old key left world-readable
    logger.init(force=True)
    assert stat.S_IMODE(os.stat(logger.key_path).st_mode) == 0o600
    assert not list(logger.key_path.parent.glob(".*.tmp"))


def test_reinit_does_not_follow_planted_symlink(logger, tmp_path):
    target = tmp_path / "victim.txt"
    target.write_text("untouched")
    logger.key_path.unlink()
    logger.key_path.symlink_to(target)
    logger.init(force=True)                        # replaces the link, never writes through it
    assert target.read_text() == "untouched"
    assert not logger.key_path.is_symlink()
    assert stat.S_IMODE(os.stat(logger.key_path).st_mode) == 0o600


def test_scenario_rebase_keeps_shape(logger):
    """`scenario --end-at` moves every time together: same temperatures, same grid, same order."""
    sc = scenario.load(SCEN / "case_a.yaml")
    moved = scenario.end_at(sc, 1_700_000_000)
    a, b = scenario.build(sc), scenario.build(moved)
    assert [t for _, t in a.readings] == [t for _, t in b.readings]
    delta = b.readings[0][0] - a.readings[0][0]
    assert all(y[0] - x[0] == delta for x, y in zip(a.readings, b.readings))
    assert [k for _, k in b.checkpoints] == [k for _, k in a.checkpoints]
    assert scenario.ts_of(moved["logger_stop"]) <= 1_700_000_000 < \
        scenario.ts_of(moved["logger_stop"]) + 60


def test_naive_timestamp_is_utc():
    assert scenario.ts_of("2026-12-05T12:20:00") == scenario.ts_of("2026-12-05T12:20:00Z")
