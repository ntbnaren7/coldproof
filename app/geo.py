"""Geofence engine (G6).

Places are polygons from a traceable source (OpenStreetMap way id, or a verified on-site
registration). A scan's GPS fix is a circle (point + reported accuracy). Against a place with
an allowed margin `buffer_m` around its footprint:

    pass  -> the whole accuracy circle lies within footprint + buffer   (d + acc <= buffer)
    fail  -> the whole circle lies outside footprint + buffer           (d - acc >  buffer)
    flag  -> anything in between, accuracy worse than MAX_ACCURACY_M, or no verified place

where d = distance from the point to the footprint (0 inside). A flag or fail sends the shipment
to manual review (rule 31); geofence never produces money on its own. There is no fallback to a
guessed polygon: no verified place means "flag".

Coordinates arrive as integers in 1e-7 degrees (they are hashed and signed). Geometry is computed
in floats on a local metric projection, which is accurate to well under a metre over the few-km
extents involved; results are rounded to whole metres before being stored.
"""

import math
from dataclasses import dataclass
from typing import Any

EARTH_RADIUS_M = 6_371_008.8
MAX_ACCURACY_M = 100
MAX_TERMINAL_AREA_M2 = 2_000_000      # a cargo terminal footprint bigger than this is a data error
MAX_PREMISES_AREA_M2 = 200_000


@dataclass(frozen=True)
class GeofenceResult:
    result: str                 # pass | flag | fail
    reason: str
    place_id: str | None = None
    distance_m: int | None = None
    accuracy_m: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"result": self.result, "reason": self.reason, "place_id": self.place_id,
                "distance_m": self.distance_m, "accuracy_m": self.accuracy_m}


# --- geometry -------------------------------------------------------------------------------

def _rings(polygon: dict) -> list[list[list[list[float]]]]:
    """GeoJSON Polygon / MultiPolygon -> list of polygons, each a list of rings [[lng, lat], ...]."""
    if polygon["type"] == "Polygon":
        return [polygon["coordinates"]]
    if polygon["type"] == "MultiPolygon":
        return polygon["coordinates"]
    raise ValueError(f"unsupported geometry type {polygon['type']!r}")


def _projector(lat0: float, lng0: float):
    kx = math.radians(1) * EARTH_RADIUS_M * math.cos(math.radians(lat0))
    ky = math.radians(1) * EARTH_RADIUS_M
    return lambda lng, lat: ((lng - lng0) * kx, (lat - lat0) * ky)


def _inside_ring(x: float, y: float, ring: list[tuple[float, float]]) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _seg_dist(px: float, py: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    (ax, ay), (bx, by) = a, b
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def distance_to_polygon_m(lat: float, lng: float, polygon: dict) -> float:
    """0 if the point is inside the polygon (outside any hole), else distance to nearest edge."""
    proj = _projector(lat, lng)
    best = math.inf
    for poly in _rings(polygon):
        rings = [[proj(p[0], p[1]) for p in ring] for ring in poly]
        outer, holes = rings[0], rings[1:]
        if _inside_ring(0.0, 0.0, outer) and not any(_inside_ring(0.0, 0.0, h) for h in holes):
            return 0.0
        for ring in rings:
            for a, b in zip(ring, ring[1:]):
                best = min(best, _seg_dist(0.0, 0.0, a, b))
    return best


def area_m2(polygon: dict) -> float:
    total = 0.0
    for poly in _rings(polygon):
        lat0 = poly[0][0][1]
        lng0 = poly[0][0][0]
        proj = _projector(lat0, lng0)
        for i, ring in enumerate(poly):
            pts = [proj(p[0], p[1]) for p in ring]
            a = abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:]))) / 2
            total += a if i == 0 else -a
    return total


def _segments_cross(p1, p2, p3, p4) -> bool:
    def orient(a, b, c):
        v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        return (v > 0) - (v < 0)
    o1, o2, o3, o4 = orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)
    return o1 * o2 < 0 and o3 * o4 < 0


def validate_polygon(polygon: Any, max_area_m2: float) -> list[str]:
    """Return a list of problems (empty = valid)."""
    errs: list[str] = []
    if not isinstance(polygon, dict) or polygon.get("type") not in ("Polygon", "MultiPolygon"):
        return ["geometry must be a GeoJSON Polygon or MultiPolygon"]
    try:
        polys = _rings(polygon)
    except (KeyError, ValueError) as e:
        return [str(e)]
    for pi, poly in enumerate(polys):
        if not poly:
            errs.append(f"polygon {pi} has no rings")
            continue
        for ri, ring in enumerate(poly):
            tag = f"polygon {pi} ring {ri}"
            if len(ring) < 4:
                errs.append(f"{tag}: fewer than 4 points")
                continue
            if ring[0] != ring[-1]:
                errs.append(f"{tag}: not closed")
            for lng, lat in ring:
                if not (-180 <= lng <= 180 and -90 <= lat <= 90):
                    errs.append(f"{tag}: coordinate out of range ({lng}, {lat})")
                    break
            segs = list(zip(ring, ring[1:]))
            for i in range(len(segs)):
                for j in range(i + 2, len(segs)):
                    if i == 0 and j == len(segs) - 1:
                        continue  # first and last segments share the closing point
                    if _segments_cross(*segs[i], *segs[j]):
                        errs.append(f"{tag}: self-intersects")
                        break
                else:
                    continue
                break
    if not errs:
        a = area_m2(polygon)
        if a <= 0:
            errs.append("zero area")
        elif a > max_area_m2:
            errs.append(f"area {int(a)} m2 exceeds limit {int(max_area_m2)} m2")
    return errs


# --- decision ---------------------------------------------------------------------------------

def check(lat_e7: int | None, lng_e7: int | None, accuracy_m: int | None,
          places: list[dict[str, Any]]) -> GeofenceResult:
    """Decide pass/flag/fail for a GPS fix against the verified places expected for this scan."""
    if not places:
        return GeofenceResult("flag", "no verified place registered for this scan")
    if lat_e7 is None or lng_e7 is None:
        return GeofenceResult("flag", "scan has no GPS fix")
    if accuracy_m is None or accuracy_m < 0:
        return GeofenceResult("flag", "GPS accuracy missing")
    lat, lng = lat_e7 / 1e7, lng_e7 / 1e7
    nearest = min(((distance_to_polygon_m(lat, lng, p["polygon_geojson"]), p) for p in places),
                  key=lambda t: t[0])
    d, place = nearest
    di = int(round(d))
    common = dict(place_id=place["id"], distance_m=di, accuracy_m=accuracy_m)
    if accuracy_m > MAX_ACCURACY_M:
        return GeofenceResult("flag", f"GPS accuracy {accuracy_m} m worse than {MAX_ACCURACY_M} m",
                              **common)
    buffer = place["buffer_m"]
    if d + accuracy_m <= buffer:
        return GeofenceResult("pass", f"within {buffer} m of {place['name']}", **common)
    if d - accuracy_m > buffer:
        return GeofenceResult("fail", f"{di} m from {place['name']} (allowed {buffer} m)", **common)
    return GeofenceResult("flag", f"accuracy circle straddles the {buffer} m boundary of "
                                  f"{place['name']}", **common)
