import asyncio
import logging
import math
from dataclasses import dataclass

import config
from geo import circle_ring, haversine_m, min_dist_to_polyline_m

OSRM_URL = "https://router.project-osrm.org/route/v1/driving"
ORS_URL = "https://api.heigit.org/openrouteservice/v2/directions/driving-car/geojson"

log = logging.getLogger("routing")


class RouteError(Exception):
    pass


@dataclass
class Route:
    distance_m: float
    duration_s: float
    coords: list


@dataclass
class Result:
    route: Route
    baseline: Route
    hits: list
    still: list
    detoured: bool


async def _osrm(http, origin, dest, alternatives: bool = False) -> list[Route]:
    return await _osrm_points(http, [origin, dest], alternatives=alternatives)


async def _osrm_points(http, points: list[tuple[float, float]], alternatives: bool = False) -> list[Route]:
    coords_part = ";".join(f"{lon},{lat}" for lat, lon in points)
    url = f"{OSRM_URL}/{coords_part}"
    params = {
        "overview": "full",
        "geometries": "geojson",
        "alternatives": "3" if (alternatives and len(points) == 2) else "false",
    }
    try:
        r = await http.get(url, params=params, timeout=30)
        if r.status_code != 200:
            raise RouteError(f"OSRM HTTP {r.status_code}: {r.text[:200]}")
        routes = r.json().get("routes") or []
        if not routes:
            raise RouteError("Маршрут не найден.")
    except RouteError:
        raise
    except Exception as exc:
        raise RouteError(f"OSRM error: {type(exc).__name__}: {exc}")
    return [Route(rt["distance"], rt["duration"], rt["geometry"]["coordinates"]) for rt in routes]


async def _ors_avoid_route(http, origin, dest, events, radius_m: float) -> Route | None:
    if not config.ORS_API_KEY:
        return None
    polygons = _build_avoid_polygons(origin, dest, events, radius_m)
    if not polygons:
        return None
    body = {
        "coordinates": [[origin[1], origin[0]], [dest[1], dest[0]]],
        "options": {
            "avoid_polygons": {
                "type": "MultiPolygon",
                "coordinates": polygons,
            }
        },
    }
    headers = {
        "Authorization": config.ORS_API_KEY,
        "Content-Type": "application/json",
    }
    try:
        r = await http.post(ORS_URL, json=body, headers=headers, timeout=25)
        if r.status_code != 200:
            log.warning("ORS avoid HTTP %s: %s", r.status_code, r.text[:200])
            return None
        features = r.json().get("features") or []
        if not features:
            return None
        feat = features[0]
        summary = feat["properties"]["summary"]
        coords = feat["geometry"]["coordinates"]
        return Route(float(summary["distance"]), float(summary["duration"]), coords)
    except Exception as exc:
        log.warning("ORS avoid error: %s", type(exc).__name__)
        return None


def _build_avoid_polygons(origin, dest, events, radius_m: float) -> list:
    mid_lat = (origin[0] + dest[0]) / 2
    mid_lon = (origin[1] + dest[1]) / 2
    ordered = sorted(events, key=lambda e: haversine_m(mid_lat, mid_lon, e.lat, e.lon))
    polygons = []
    for e in ordered[:40]:
        if haversine_m(origin[0], origin[1], e.lat, e.lon) <= radius_m + 35:
            continue
        if haversine_m(dest[0], dest[1], e.lat, e.lon) <= radius_m + 35:
            continue
        polygons.append([circle_ring(e.lat, e.lon, radius_m)])
    return polygons


def _candidate_via_points(origin, dest, hits, all_events, radius_m: float) -> list[tuple[float, float]]:
    if not hits:
        return []
    ref_lat = origin[0]
    kx = 111320.0 * math.cos(math.radians(ref_lat))
    ky = 110540.0
    dx = (dest[1] - origin[1]) * kx
    dy = (dest[0] - origin[0]) * ky
    norm = math.hypot(dx, dy)
    if norm < 1.0:
        px, py = 1.0, 0.0
    else:
        px, py = -dy / norm, dx / norm

    targets = [hits[0]]
    if len(hits) > 1:
        avg_lat = sum(e.lat for e in hits) / len(hits)
        avg_lon = sum(e.lon for e in hits) / len(hits)
        targets.append(type("Anchor", (), {"lat": avg_lat, "lon": avg_lon})())

    candidates = []
    for anchor in targets:
        for scale in (1.9, 3.4):
            offset = radius_m * scale
            for sign in (1.0, -1.0):
                cand_lat = anchor.lat + (sign * py * offset) / ky
                cand_lon = anchor.lon + (sign * px * offset) / kx
                if any(haversine_m(cand_lat, cand_lon, ev.lat, ev.lon) <= radius_m * 0.9 for ev in all_events):
                    continue
                candidates.append((cand_lat, cand_lon))
    return candidates[:6]


async def _osrm_via_detour(http, origin, dest, base: Route, hits, all_events, radius_m: float) -> tuple[Route, list] | None:
    candidates = _candidate_via_points(origin, dest, hits, all_events, radius_m)
    if not candidates:
        return None

    async def probe(via_point):
        try:
            routes = await _osrm_points(http, [origin, via_point, dest], alternatives=False)
            return routes[0]
        except RouteError:
            return None

    results = await asyncio.gather(*(probe(pt) for pt in candidates))
    max_dist = max(base.distance_m * 2.8, base.distance_m + 3500.0)
    best_route = None
    best_still = None
    for candidate_route in results:
        if candidate_route is None or candidate_route.distance_m > max_dist:
            continue
        still = events_near(candidate_route.coords, all_events, radius_m)
        if best_route is None or (len(still), candidate_route.duration_s) < (len(best_still), best_route.duration_s):
            best_route = candidate_route
            best_still = still
    if best_route is None:
        return None
    return best_route, best_still


def events_near(coords, events, radius_m):
    return [e for e in events if min_dist_to_polyline_m(e.lat, e.lon, coords) <= radius_m]


def _pick_better(current_route: Route, current_still: list, cand_route: Route | None, cand_still: list | None) -> tuple[Route, list]:
    if cand_route is None or cand_still is None:
        return current_route, current_still
    if len(cand_still) < len(current_still):
        return cand_route, cand_still
    if len(cand_still) == len(current_still) and cand_route.duration_s < current_route.duration_s * 0.92:
        return cand_route, cand_still
    return current_route, current_still


async def build_route(http, origin, dest, events, radius_m=None) -> Result:
    radius_m = radius_m or config.AVOID_RADIUS_M
    routes = await _osrm(http, origin, dest, alternatives=bool(events))
    base = routes[0]
    hits = events_near(base.coords, events, radius_m)
    if not hits:
        return Result(base, base, [], [], False)

    best_route = base
    best_still = hits
    for alt in routes[1:]:
        still = events_near(alt.coords, events, radius_m)
        best_route, best_still = _pick_better(best_route, best_still, alt, still)

    if best_still:
        ors_route = await _ors_avoid_route(http, origin, dest, events, radius_m)
        if ors_route is not None:
            ors_still = events_near(ors_route.coords, events, radius_m)
            best_route, best_still = _pick_better(best_route, best_still, ors_route, ors_still)

    if best_still:
        via_res = await _osrm_via_detour(http, origin, dest, base, best_still, events, radius_m)
        if via_res is not None:
            best_route, best_still = _pick_better(best_route, best_still, via_res[0], via_res[1])

    detoured = best_route is not base
    return Result(best_route, base, hits, best_still, detoured)
