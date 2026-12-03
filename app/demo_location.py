"""Demo-only GPS trace generator (used by the admin 'simulate location' control and scenario replays).

Produces a realistic trace inside a verified place: several fixes over ~10 s with metre-level
wander and varying accuracy, exactly what a real phone sends. It is only reachable when
DEMO_MODE is on, and every scan built with it is stored with location_source = 'simulated'
and labelled as such. Deterministic for a given seed so replays are repeatable.
"""

import math
import random

from app.geo import EARTH_RADIUS_M, _rings

M_PER_DEG = math.radians(1) * EARTH_RADIUS_M


def place_anchor(place: dict) -> tuple[float, float]:
    """Mean of the outer-ring vertices of the first polygon: inside for the convex-ish footprints
    we seed (tests assert it passes the geofence)."""
    ring = _rings(place["polygon_geojson"])[0][0][:-1]
    return sum(p[1] for p in ring) / len(ring), sum(p[0] for p in ring) / len(ring)


def trace(place: dict, end_ms: int, *, n: int = 6, span_ms: int = 10_000,
          seed: int = 0) -> list[dict]:
    rng = random.Random(seed)
    lat0, lng0 = place_anchor(place)
    fixes = []
    north = east = 0.0
    for i in range(n):
        north += rng.uniform(-2.5, 2.5)
        east += rng.uniform(-2.5, 2.5)
        lat = lat0 + north / M_PER_DEG
        lng = lng0 + east / (M_PER_DEG * math.cos(math.radians(lat0)))
        fixes.append({
            "lat_e7": round(lat * 1e7), "lng_e7": round(lng * 1e7),
            "accuracy_m": rng.randint(6, 18),
            "t_ms": end_ms - span_ms + i * span_ms // (n - 1),
        })
    return fixes
