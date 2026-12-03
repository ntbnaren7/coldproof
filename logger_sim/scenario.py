"""Scenario files -> a full signed logger timeline (readings + checkpoint records).

A scenario fixes the clock (simulated, deterministic) so the same file always yields the same
temperatures and checkpoint positions; only the signatures differ per key. See scenarios/*.yaml.

Checkpoint records here carry OFFLINE-<KIND> codes. In a live run (step 7) the scan page fetches
a real one-time code from the server and the logger signs that instead.
"""

import copy
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from logger_sim.device import Logger

KINDS = ("dispatch", "handover", "collection", "delivery")
MAX_STEP_MC = 1900          # never jump >= 2 C between readings (verifier flags > 2 C / 5 min)


class ScenarioError(ValueError):
    pass


def ts_of(value: Any) -> int:
    try:
        dt = value if isinstance(value, datetime) else \
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as e:
        raise ScenarioError(f"bad timestamp {value!r}") from e
    if dt.tzinfo is None:          # no zone given: UTC, never the machine's local time
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


@dataclass
class Timeline:
    readings: list[tuple[int, int]]          # (ts, temp_mC)
    checkpoints: list[tuple[int, str]]       # (ts, kind)


def load(path: str | Path) -> dict:
    data = yaml.safe_load(Path(path).read_text())
    for k in ("shipment_id", "device_id", "seed", "interval_s", "logger_start", "logger_stop",
              "range_mC", "baseline", "checkpoints"):
        if k not in data:
            raise ScenarioError(f"scenario missing {k!r}")
    if sorted(data["checkpoints"]) != sorted(KINDS):
        raise ScenarioError(f"scenario needs exactly the checkpoints {KINDS}")
    return data


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def shift(sc: dict, seconds: int) -> dict:
    """Copy of the scenario with every time moved by `seconds` (shape and grid unchanged)."""
    out = copy.deepcopy(sc)
    for k in ("logger_start", "logger_stop"):
        out[k] = _iso(ts_of(sc[k]) + seconds)
    out["checkpoints"] = {k: _iso(ts_of(v) + seconds) for k, v in sc["checkpoints"].items()}
    for key, field in (("excursions", "start"), ("gaps", "start"), ("gaps", "end"),
                       ("tamper", "at")):
        for item in out.get(key, []) or []:
            item[field] = _iso(ts_of(item[field]) + seconds)
    return out


def end_at(sc: dict, when: int) -> dict:
    """Rebase so the logger stops at `when` (Unix s), keeping the reading grid on whole minutes."""
    delta = when - ts_of(sc["logger_stop"])
    return shift(sc, delta - delta % 60)


def build(sc: dict) -> Timeline:
    interval = int(sc["interval_s"])
    start, stop = ts_of(sc["logger_start"]), ts_of(sc["logger_stop"])
    lo, hi = sc["range_mC"]["min"], sc["range_mC"]["max"]
    b = sc["baseline"]
    rng = random.Random(sc["seed"])

    gaps = [(ts_of(g["start"]), ts_of(g["end"])) for g in sc.get("gaps", [])]
    grid = [t for t in range(start, stop + 1, interval)
            if not any(gs <= t < ge for gs, ge in gaps)]

    # Baseline: bounded random walk (real probes are never perfectly flat).
    temps: dict[int, int] = {}
    cur = b["center_mC"]
    for t in grid:
        cur += rng.randint(-b["wander_mC"], b["wander_mC"])
        cur = max(b["min_mC"], min(b["max_mC"], cur))
        temps[t] = cur
    if not (lo <= b["min_mC"] and b["max_mC"] <= hi):
        raise ScenarioError("baseline must stay inside the agreed range")

    # Excursions: exact values on the grid, with physical ramps into and out of them.
    fixed: set[int] = set()
    for ex in sc.get("excursions", []):
        t0 = ts_of(ex["start"])
        if (t0 - start) % interval:
            raise ScenarioError(f"excursion start {ex['start']} is not on the reading grid")
        for i, v in enumerate(ex["values_mC"]):
            t = t0 + i * interval
            if t not in temps:
                raise ScenarioError(f"excursion reading at {t} falls outside the logger run")
            temps[t] = v
            fixed.add(t)
    ordered = sorted(temps)
    def clamp_toward(j: int, ref: int) -> bool:
        """Pull non-fixed reading j to within MAX_STEP_MC of ref (warm or cold). True if moved."""
        t = ordered[j]
        if t in fixed or abs(temps[t] - ref) <= MAX_STEP_MC:
            return False
        temps[t] = ref + (MAX_STEP_MC if temps[t] > ref else -MAX_STEP_MC)
        return True

    for i, t in enumerate(ordered):                 # ramp in: walk backwards from each fixed run
        if t in fixed and i > 0 and ordered[i - 1] not in fixed:
            j = i - 1
            while j >= 0 and clamp_toward(j, temps[ordered[j + 1]]):
                j -= 1
    for i in range(1, len(ordered)):                # ramp out: walk forwards
        clamp_toward(i, temps[ordered[i - 1]])
    for t in ordered:                               # ramps must not create new excursions
        if t not in fixed and not lo <= temps[t] <= hi:
            raise ScenarioError(f"ramp at {t} leaves the range; space excursions further apart")

    cps = sorted((ts_of(v), k) for k, v in sc["checkpoints"].items())
    if [k for _, k in cps] != list(KINDS):
        raise ScenarioError("checkpoints must be in order dispatch < handover < collection < delivery")
    if not (start <= cps[0][0] and cps[-1][0] <= stop):
        raise ScenarioError("checkpoints must fall inside the logger run")
    return Timeline([(t, temps[t]) for t in ordered], cps)


def run(sc: dict, logger: Logger, *, force: bool = True) -> list[dict]:
    """Write the full signed chain for a scenario. Returns the envelopes."""
    tl = build(sc)
    sid = sc["shipment_id"]
    logger.start(sid, force=force)
    events = [(t, 0, "reading", v) for t, v in tl.readings] + \
             [(t, 1, "checkpoint", k) for t, k in tl.checkpoints]   # reading first on a tie
    for t, _, kind, val in sorted(events):
        if kind == "reading":
            logger.read(sid, val, t)
        else:
            logger.sign_challenge(sid, f"OFFLINE-{val.upper()}", t)
    envs = logger.envelopes(sid)
    for edit in sc.get("tamper", []):               # demo: edit AFTER signing, without the key
        t = ts_of(edit["at"])
        hit = [e for e in envs if e["record"]["ts"] == t and e["record"]["type"] == "reading"]
        if not hit:
            raise ScenarioError(f"tamper target {edit['at']} has no reading")
        hit[0]["record"]["temp_mC"] = edit["temp_mC"]
    if sc.get("tamper"):
        logger.overwrite_for_demo(sid, envs)
    return envs
