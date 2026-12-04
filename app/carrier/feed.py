"""Airline cargo status and the two checks that use it (HANDOFF 9.2 G7, G8; 18.2).

Production source: the airline's / forwarder's status messages for the air waybill (IATA
Cargo-IMP FSU or ONE Record): RCS = accepted from the shipper at origin, DEP, ARR, RCF = received
at destination, DLV = delivered to the consignee. This build has no airline integration, so it
uses a MOCK feed (`source` starts with "mock_feed"): the EK531 COK->DXB timeline in seed/, shifted
to line up with a trip's dispatch time. It is labelled wherever it is shown.

Both checks are pure functions and can only ever say "pass" or "flag". A flag sends the shipment
to manual review (G14); airline data never creates or moves money on its own.

G7 carrier corroboration: the handover scan must sit within the terms' tolerance (default 60 min)
   of RCS at the origin station; the collection scan within the tolerance of DLV at the
   destination station. No airline record for the AWB = cannot corroborate = flag.
G8 flight plausibility: handover before the flight departs, collection after it lands, and the
   flight's block time inside the route's known range.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import settings

SEED = Path(__file__).resolve().parents[2] / "seed"
TEMPLATE_DISPATCH = int(datetime(2026, 12, 4, 22, 30, tzinfo=UTC).timestamp())
DEFAULT_TOLERANCE_S = 3600


def _ts(v: Any) -> int:
    if isinstance(v, datetime):
        return int(v.timestamp())
    return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())


def _hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%d %b %H:%M UTC")


def _mins(s: int) -> str:
    s = abs(s)
    return f"{s // 3600} h {s % 3600 // 60:02d} min" if s >= 3600 else f"{s // 60} min"


def insert_mock_feed(conn, awb: str, dispatch_ts: int, source: str = "mock_feed") -> int:
    """Demo only: the seeded EK531 events + flight for `awb`, aligned to this trip's dispatch.
    Written once per AWB: a second call never adds a second, shifted set. Returns events written."""
    if conn.execute("SELECT 1 FROM carrier_events WHERE awb_number = %s LIMIT 1",
                    (awb,)).fetchone():
        return 0
    delta = dispatch_ts - TEMPLATE_DISPATCH
    n = 0
    for ev in json.loads((SEED / "carrier_events.json").read_text()):
        cur = conn.execute(
            "INSERT INTO carrier_events (awb_number, status_code, station, event_at, source)"
            " VALUES (%s, %s, %s, to_timestamp(%s), %s) ON CONFLICT DO NOTHING",
            (awb, ev["code"], ev["station"], _ts(ev["at"]) + delta, source))
        n += cur.rowcount
    for f in json.loads((SEED / "flights.json").read_text()):
        conn.execute(
            "INSERT INTO flights (awb_number, flight_no, sched_dep, sched_arr, actual_dep,"
            " actual_arr) VALUES (%s, %s, to_timestamp(%s), to_timestamp(%s), to_timestamp(%s),"
            " to_timestamp(%s)) ON CONFLICT DO NOTHING",
            (awb, f["flight_no"], _ts(f["sched_dep"]) + delta, _ts(f["sched_arr"]) + delta,
             _ts(f["actual_dep"]) + delta, _ts(f["actual_arr"]) + delta))
    return n


@dataclass(frozen=True)
class Check:
    guardrail: str          # G7 / G8
    kind: str               # handover / collection
    result: str             # pass / flag
    why: str
    detail: dict[str, Any]

    def as_guard(self, checkpoint_id: str | None) -> dict[str, Any]:
        return {"guardrail": self.guardrail, "result": self.result, "kind": self.kind,
                "checkpoint_id": checkpoint_id, "why": self.why, "computed": True}


def g7(scans: dict[str, int], events: list[dict], origin: str | None, dest: str | None,
       tolerance_s: int = DEFAULT_TOLERANCE_S, awb: str | None = None) -> list[Check]:
    """scans: kind -> server time (s). events: rows with status_code, station, event_at."""
    out = []
    for kind, code, station, label in (("handover", "RCS", origin, "accepted the cargo"),
                                       ("collection", "DLV", dest, "released the cargo")):
        if kind not in scans:
            continue
        if not awb:
            out.append(Check("G7", kind, "flag", "no air waybill to look up", {}))
            continue
        hits = [_ts(e["event_at"]) for e in events
                if e["status_code"] == code and (station is None or e["station"] == station)]
        if not hits:
            out.append(Check("G7", kind, "flag", f"the airline has no {code} record at "
                             f"{station or 'the station'} for AWB {awb}: cannot corroborate",
                             {"code": code, "station": station}))
            continue
        at = min(hits, key=lambda t: abs(t - scans[kind]))
        gap = scans[kind] - at
        ok = abs(gap) <= tolerance_s
        why = (f"airline {label} at {_hm(at)} ({code}); the {kind} scan was "
               f"{_mins(gap)} {'after' if gap >= 0 else 'before'} that"
               + ("" if ok else f", beyond the {_mins(tolerance_s)} tolerance"))
        out.append(Check("G7", kind, "pass" if ok else "flag", why,
                         {"code": code, "event_at": at, "scan_at": scans[kind], "gap_s": gap,
                          "tolerance_s": tolerance_s}))
    return out


def g8(scans: dict[str, int], flight: dict | None, route: dict | None,
       awb: str | None = None) -> list[Check]:
    if "handover" not in scans and "collection" not in scans:
        return []
    if flight is None:
        kind = "collection" if "collection" in scans else "handover"
        return [Check("G8", kind, "flag", f"no flight on record for AWB {awb or '?'}", {})]
    dep = _ts(flight["actual_dep"] or flight["sched_dep"])
    arr = _ts(flight["actual_arr"] or flight["sched_arr"])
    fno = flight["flight_no"]
    out = []
    if "handover" in scans:
        ok = scans["handover"] <= dep
        out.append(Check("G8", "handover", "pass" if ok else "flag",
                         f"{fno} departed {_hm(dep)}; handover was "
                         f"{_mins(dep - scans['handover'])} {'before' if ok else 'after'} that",
                         {"flight": fno, "dep": dep, "scan_at": scans["handover"]}))
    if "collection" in scans:
        ok = scans["collection"] >= arr
        block = arr - dep
        why = (f"{fno} landed {_hm(arr)}; collection was "
               f"{_mins(scans['collection'] - arr)} {'after' if ok else 'before'} that")
        if route and flight.get("legs", 1) == 1 and \
                not (route["min_block_s"] <= block <= route["max_block_s"]):
            ok = False
            why += (f"; flight time {_mins(block)} is outside the route's "
                    f"{_mins(route['min_block_s'])} to {_mins(route['max_block_s'])}")
        out.append(Check("G8", "collection", "pass" if ok else "flag", why,
                         {"flight": fno, "arr": arr, "block_s": block,
                          "scan_at": scans["collection"]}))
    return out


def checks_for(conn, s: dict, checkpoints: list[dict], tolerance_s: int | None) -> list[dict]:
    """G7 + G8 for a shipment from stored rows, as verifier guard dicts (computed fresh)."""
    by_kind = {c["kind"]: c for c in checkpoints}
    scans = {k: int(by_kind[k]["server_received_at"].timestamp())
             for k in ("handover", "collection") if k in by_kind}
    if not scans:
        return []
    awb = (by_kind.get("handover") or {}).get("awb_number") or s.get("awb_number")
    # Mock airline data may only ever corroborate a demo shipment in demo mode.
    mock_ok = bool(settings.demo_mode and s.get("is_demo"))
    events = [e for e in conn.execute(
        "SELECT status_code, station, event_at, source FROM carrier_events WHERE awb_number = %s",
        (awb,)).fetchall() if mock_ok or not e["source"].startswith("mock_feed")] if awb else []
    flight = None
    if awb and (mock_ok or any(not e["source"].startswith("mock_feed") for e in events)):
        legs = conn.execute("SELECT * FROM flights WHERE awb_number = %s ORDER BY sched_dep",
                            (awb,)).fetchall()
        if legs:
            # Connections: first leg's departure, last leg's arrival; route block time is only
            # meaningful for a direct flight (single leg).
            flight = {**legs[0], "actual_arr": legs[-1]["actual_arr"],
                      "sched_arr": legs[-1]["sched_arr"],
                      "flight_no": "+".join(f["flight_no"] for f in legs),
                      "legs": len(legs)}
    route = conn.execute("SELECT * FROM routes WHERE origin_iata = %s AND dest_iata = %s",
                         (s.get("origin_iata"), s.get("dest_iata"))).fetchone()
    tol = tolerance_s if isinstance(tolerance_s, int) and not isinstance(tolerance_s, bool) \
        and tolerance_s >= 0 else DEFAULT_TOLERANCE_S          # 0 = exact match, as agreed
    res = g7(scans, events, s.get("origin_iata"), s.get("dest_iata"), tol, awb) + \
        g8(scans, flight, route, awb)
    return [c.as_guard(by_kind[c.kind]["id"] if c.kind in by_kind else None) | {
        "detail": c.detail} for c in res]
