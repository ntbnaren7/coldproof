"""Location integrity: is this GPS fix a real, live reading from the place it claims? (G6b)

The geofence (geo.py) answers "is the claimed point at the right place". This module answers
"should we believe the claimed point at all". A phone's GPS can be faked (mock-location apps,
browser devtools, scripted requests), so no single signal is trusted. Each signal returns
pass / flag / fail and the worst one wins. A flag or fail sends the shipment to manual review
(rule 31); none of these signals can create a discount or a claim on its own.

Signals implemented (web scan page):
  S1 simulation policy   simulated coordinates are accepted only when DEMO_MODE is on, the
                         shipment is a demo shipment and the actor is an admin. Otherwise the
                         scan is REJECTED at ingest. Simulated scans are labelled on the evidence
                         page and invoice ("SIMULATED LOCATION").
  S2 live trace          >= 3 fixes collected over >= 5 s by watchPosition, not one point.
  S3 natural jitter      real GNSS wanders by metres and its accuracy estimate changes; a trace
                         with identical coordinates AND identical accuracy is typical of mock
                         providers and scripts.
  S4 self-consistency    fixes must stay within their own accuracy of each other and imply no
                         movement faster than walking/vehicle speed while "standing" at a site.
  S5 freshness           fix timestamps must be recent relative to server receipt (no replay
                         of a trace recorded earlier); phone clock is only compared, never used.
  S6 network country     when the network edge reports a country (e.g. CF-IPCountry header via
                         the tunnel), it must match the expected place's country.
  S7 travel physics      server-time gap since the previous scan of this shipment must be long
                         enough to travel the distance by road (ground legs).

Independent corroboration that GPS spoofing cannot touch (other modules):
  G2 logger-bound checkpoint, G7 airline RCS/DLV events for the AWB, G8 flight window,
  G13 role-bound scanner key. Production adds device attestation (Play Integrity / App Attest
  in a native scanner app, Android's isMock flag) — not available to a web page.
"""

import math
from dataclasses import dataclass, field
from typing import Any

from app.geo import EARTH_RADIUS_M

MIN_FIXES = 3
MIN_TRACE_S = 5
MAX_FIX_AGE_S = 120           # newest fix may be at most this old at server receipt
MAX_FIX_FUTURE_S = 30         # phone clock may run ahead a little
MAX_STANDING_SPEED_MS = 15    # ~54 km/h between fixes while scanning at a site
MAX_ROAD_SPEED_KMH = 90       # average door-to-door road speed for ground legs
ROAD_DETOUR_FACTOR = 1.3      # road distance vs straight line

SIGNAL_ORDER = {"pass": 0, "flag": 1, "fail": 2}


class SimulationNotAllowed(PermissionError):
    """Raised at ingest: simulated coordinates outside the demo policy are rejected outright."""


@dataclass(frozen=True)
class Signal:
    code: str
    result: str
    reason: str


@dataclass
class IntegrityResult:
    result: str
    signals: list[Signal] = field(default_factory=list)
    simulated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"result": self.result, "simulated": self.simulated,
                "signals": [{"code": s.code, "result": s.result, "reason": s.reason}
                            for s in self.signals]}


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _ll(fix: dict) -> tuple[float, float]:
    return fix["lat_e7"] / 1e7, fix["lng_e7"] / 1e7


# --- S1 ------------------------------------------------------------------------------------

def check_simulation_policy(source: str, *, demo_mode: bool, shipment_is_demo: bool,
                            actor_party: str, admin_grant: bool = False) -> Signal:
    """Simulation needs DEMO_MODE, a demo shipment, and an admin: either the admin scans, or an
    admin armed a single-use grant for this exact (shipment, kind) that the scanning party uses
    (so the right party still makes the scan, G13)."""
    if source == "device_gps":
        return Signal("S1", "pass", "live device GPS")
    if source != "simulated":
        raise SimulationNotAllowed(f"unknown location source {source!r}")
    if not demo_mode:
        raise SimulationNotAllowed("simulated location is disabled on this server")
    if not shipment_is_demo:
        raise SimulationNotAllowed("simulated location is only allowed on demo shipments")
    if actor_party != "admin" and not admin_grant:
        raise SimulationNotAllowed("only an admin can simulate a location")
    how = "admin" if actor_party == "admin" else "armed by an admin for this scan"
    return Signal("S1", "pass", f"SIMULATED LOCATION (demo mode, {how}, demo shipment)")


# --- S2..S5 --------------------------------------------------------------------------------

def check_trace(fixes: list[dict], server_received_ms: int) -> list[Signal]:
    if len(fixes) < MIN_FIXES:
        return [Signal("S2", "flag", f"{len(fixes)} GPS fix(es); need {MIN_FIXES}")]
    fixes = sorted(fixes, key=lambda f: f["t_ms"])
    span_s = (fixes[-1]["t_ms"] - fixes[0]["t_ms"]) / 1000
    out = [Signal("S2", "pass", f"{len(fixes)} fixes over {span_s:.0f} s") if span_s >= MIN_TRACE_S
           else Signal("S2", "flag", f"trace spans {span_s:.1f} s; need {MIN_TRACE_S} s")]

    coords = {(f["lat_e7"], f["lng_e7"]) for f in fixes}
    accs = {f["accuracy_m"] for f in fixes}
    if len(coords) == 1 and len(accs) == 1:
        out.append(Signal("S3", "flag", "identical coordinates and accuracy in every fix "
                                        "(typical of mock location)"))
    else:
        out.append(Signal("S3", "pass", "natural GNSS variation"))

    worst = "pass"
    reason = "fixes agree with each other"
    max_acc = max(accs)
    for a, b in zip(fixes, fixes[1:]):
        d = haversine_m(*_ll(a), *_ll(b))
        dt = max((b["t_ms"] - a["t_ms"]) / 1000, 0.001)
        if d > 2 * max_acc + 20:
            worst, reason = "flag", f"fix jumped {d:.0f} m, beyond reported accuracy {max_acc} m"
        if d / dt > MAX_STANDING_SPEED_MS and d > max_acc:
            worst, reason = "flag", f"implied speed {d / dt:.0f} m/s while scanning"
    out.append(Signal("S4", worst, reason))

    age_s = (server_received_ms - fixes[-1]["t_ms"]) / 1000
    if age_s > MAX_FIX_AGE_S:
        out.append(Signal("S5", "fail", f"newest fix is {age_s:.0f} s older than server receipt"))
    elif age_s < -MAX_FIX_FUTURE_S:
        out.append(Signal("S5", "flag", f"fix timestamps {-age_s:.0f} s in the future"))
    else:
        out.append(Signal("S5", "pass", f"newest fix {max(age_s, 0):.0f} s before receipt"))
    return out


# --- S6, S7 --------------------------------------------------------------------------------

def check_network_country(network_country: str | None, expected_country: str | None) -> Signal:
    if not network_country or not expected_country:
        return Signal("S6", "pass", "network country not available (not counted)")
    if network_country.upper() != expected_country.upper():
        return Signal("S6", "flag", f"network in {network_country.upper()}, "
                                    f"place in {expected_country.upper()}")
    return Signal("S6", "pass", f"network country {network_country.upper()} matches")


def check_travel(prev: dict | None, lat_e7: int, lng_e7: int, received_s: int) -> Signal:
    """prev = {lat_e7, lng_e7, received_s, kind} of the previous ground scan of this shipment."""
    if prev is None:
        return Signal("S7", "pass", "first scan of the shipment")
    d_km = haversine_m(prev["lat_e7"] / 1e7, prev["lng_e7"] / 1e7, lat_e7 / 1e7, lng_e7 / 1e7) / 1000
    need_s = d_km * ROAD_DETOUR_FACTOR / MAX_ROAD_SPEED_KMH * 3600
    have_s = received_s - prev["received_s"]
    if have_s < 0:
        return Signal("S7", "fail", "scan received before the previous scan")
    if have_s < need_s:
        return Signal("S7", "fail", f"{d_km:.0f} km from the {prev['kind']} scan in "
                                    f"{have_s / 60:.0f} min; needs at least {need_s / 60:.0f} min")
    return Signal("S7", "pass", f"{d_km:.0f} km in {have_s / 60:.0f} min is possible by road")


# --- combine -------------------------------------------------------------------------------

def assess(*, source: str, fixes: list[dict], server_received_ms: int, demo_mode: bool,
           shipment_is_demo: bool, actor_party: str, network_country: str | None,
           admin_grant: bool = False,
           expected_country: str | None, prev_ground_scan: dict | None) -> IntegrityResult:
    """Run every signal. Raises SimulationNotAllowed if simulation is outside policy."""
    s1 = check_simulation_policy(source, demo_mode=demo_mode, shipment_is_demo=shipment_is_demo,
                                 actor_party=actor_party, admin_grant=admin_grant)
    signals = [s1, *check_trace(fixes, server_received_ms)]
    simulated = source == "simulated"
    if not simulated:
        signals.append(check_network_country(network_country, expected_country))
    if fixes:
        last = max(fixes, key=lambda f: f["t_ms"])
        signals.append(check_travel(prev_ground_scan, last["lat_e7"], last["lng_e7"],
                                    server_received_ms // 1000))
    worst = max((s.result for s in signals), key=SIGNAL_ORDER.__getitem__)
    return IntegrityResult(worst, signals, simulated)
