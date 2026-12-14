import asyncio
import logging
import math
import time
from dataclasses import dataclass

import config
from geo import _point_segment_m, circle_ring, haversine_m, min_dist_to_polyline_m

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
    url = f"{config.OSRM_BASE_URL}/{coords_part}"
    params = {
        "overview": "full",
        "geometries": "geojson",
        "alternatives": "3" if (alternatives and len(points) == 2) else "false",
    }
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            r = await http.get(url, params=params, timeout=25)
            if r.status_code in {429, 502, 503, 504}:
                if attempt < 2:
                    await asyncio.sleep(0.6 * (2**attempt))
                    continue
                raise RouteError(f"OSRM HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code != 200:
                raise RouteError(f"OSRM HTTP {r.status_code}: {r.text[:200]}")
            routes = r.json().get("routes") or []
            if not routes:
                raise RouteError("Маршрут не найден.")
            return [Route(rt["distance"], rt["duration"], rt["geometry"]["coordinates"]) for rt in routes]
        except RouteError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(0.5 * (2**attempt))
                continue
    raise RouteError(f"OSRM error: {type(last_exc).__name__}: {last_exc}")


async def _ors_basic_route(http, origin, dest) -> Route | None:
    if not config.ORS_API_KEY:
        return None
    body = {"coordinates": [[origin[1], origin[0]], [dest[1], dest[0]]]}
    headers = {"Authorization": config.ORS_API_KEY, "Content-Type": "application/json"}
    try:
        r = await http.post(ORS_URL, json=body, headers=headers, timeout=25)
        if r.status_code != 200:
            return None
        features = r.json().get("features") or []
        if not features:
            return None
        feat = features[0]
        summary = feat["properties"]["summary"]
        coords = feat["geometry"]["coordinates"]
        return Route(float(summary["distance"]), float(summary["duration"]), coords)
    except Exception as exc:
        log.warning("ORS basic fallback error: %s", type(exc).__name__)
        return None


async def _ors_post_avoid(http, origin, dest, polygons: list) -> Route | None:
    if not config.ORS_API_KEY or not polygons:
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


def _build_avoid_polygons(
    origin,
    dest,
    events,
    radius_m: float,
    endpoint_radius_m: float | None = None,
    endpoint_zone_m: float = 0.0,
    baseline_coords: list | None = None,
) -> list:
    if baseline_coords and len(baseline_coords) >= 2:
        ordered = sorted(events, key=lambda e: min_dist_to_polyline_m(e.lat, e.lon, baseline_coords))
    else:
        ordered = sorted(
            events,
            key=lambda e: _point_segment_m(e.lat, e.lon, origin[0], origin[1], dest[0], dest[1]),
        )
    polygons = []
    for e in ordered[:40]:
        d_orig = haversine_m(origin[0], origin[1], e.lat, e.lon)
        d_dest = haversine_m(dest[0], dest[1], e.lat, e.lon)
        r = radius_m
        if endpoint_radius_m is not None and min(d_orig, d_dest) <= endpoint_zone_m:
            r = endpoint_radius_m
        if d_orig <= r + 35 or d_dest <= r + 35:
            continue
        polygons.append([circle_ring(e.lat, e.lon, r)])
    return polygons


async def _ors_avoid_route(
    http,
    origin,
    dest,
    events,
    radius_m: float,
    hits=None,
    baseline_coords: list | None = None,
) -> Route | None:
    if not config.ORS_API_KEY or not events:
        return None
    polygons = _build_avoid_polygons(origin, dest, events, radius_m, baseline_coords=baseline_coords)
    if polygons:
        route = await _ors_post_avoid(http, origin, dest, polygons)
        if route is not None:
            return route

    end_r = max(120.0, radius_m * 0.55)
    zone_m = max(radius_m * 3.5, 1100.0)
    adaptive_polys = _build_avoid_polygons(
        origin,
        dest,
        events,
        radius_m,
        endpoint_radius_m=end_r,
        endpoint_zone_m=zone_m,
        baseline_coords=baseline_coords,
    )
    if adaptive_polys:
        route = await _ors_post_avoid(http, origin, dest, adaptive_polys)
        if route is not None:
            return route

    shrunk_polys = _build_avoid_polygons(origin, dest, events, end_r, baseline_coords=baseline_coords)
    if shrunk_polys:
        route = await _ors_post_avoid(http, origin, dest, shrunk_polys)
        if route is not None:
            return route

    if hits and len(hits) > 1:
        for skipped in hits[:4]:
            subset = [e for e in events if e is not skipped]
            sub_polys = _build_avoid_polygons(origin, dest, subset, radius_m, baseline_coords=baseline_coords)
            if sub_polys:
                route = await _ors_post_avoid(http, origin, dest, sub_polys)
                if route is not None:
                    return route
    return None


def _local_tangent(coords: list, lat: float, lon: float, fallback_dx: float, fallback_dy: float) -> tuple[float, float]:
    kx = 111320.0 * math.cos(math.radians(lat))
    ky = 110540.0
    best_dist = float("inf")
    best_vec = (fallback_dx, fallback_dy)
    for (lo1, la1), (lo2, la2) in zip(coords, coords[1:]):
        mx = ((lo1 + lo2) * 0.5 - lon) * kx
        my = ((la1 + la2) * 0.5 - lat) * ky
        d = math.hypot(mx, my)
        if d < best_dist:
            vx = (lo2 - lo1) * kx
            vy = (la2 - la1) * ky
            if math.hypot(vx, vy) > 1.0:
                best_dist = d
                best_vec = (vx, vy)
    return best_vec


def _candidate_via_points_for_hit(origin, dest, current_coords: list, target, all_events, radius_m: float) -> list[tuple[float, float]]:
    ref_lat = target.lat
    kx = 111320.0 * math.cos(math.radians(ref_lat))
    ky = 110540.0
    fdx = (dest[1] - origin[1]) * kx
    fdy = (dest[0] - origin[0]) * ky
    vx, vy = _local_tangent(current_coords, target.lat, target.lon, fdx, fdy)
    norm = math.hypot(vx, vy)
    if norm < 1.0:
        px, py = 1.0, 0.0
    else:
        px, py = -vy / norm, vx / norm

    candidates = []
    for scale in (2.0, 3.6, 5.2):
        offset = radius_m * scale
        for sign in (1.0, -1.0):
            cand_lat = target.lat + (sign * py * offset) / ky
            cand_lon = target.lon + (sign * px * offset) / kx
            if any(haversine_m(cand_lat, cand_lon, ev.lat, ev.lon) <= radius_m * 0.9 for ev in all_events):
                continue
            candidates.append((cand_lat, cand_lon))
    return candidates


def _insert_waypoint_ordered(waypoints: list[tuple[float, float]], new_wp: tuple[float, float]) -> list[tuple[float, float]]:
    if len(waypoints) <= 2:
        return [waypoints[0], new_wp, waypoints[-1]]
    best_idx = 1
    best_cost = float("inf")
    for idx in range(1, len(waypoints)):
        a = waypoints[idx - 1]
        b = waypoints[idx]
        cost = (
            haversine_m(a[0], a[1], new_wp[0], new_wp[1])
            + haversine_m(new_wp[0], new_wp[1], b[0], b[1])
            - haversine_m(a[0], a[1], b[0], b[1])
        )
        if cost < best_cost:
            best_cost = cost
            best_idx = idx
    return [*waypoints[:best_idx], new_wp, *waypoints[best_idx:]]


def _min_clearance_m(coords, still) -> float:
    if not still:
        return float("inf")
    return min(min_dist_to_polyline_m(e.lat, e.lon, coords) for e in still)


def _route_risk_score(coords, still, now: float | None = None) -> float:
    if not still:
        return 0.0
    now = now if now is not None else time.time()
    total = 0.0
    for ev in still:
        age_min = max(0.0, (now - ev.ts) / 60.0)
        freshness = max(0.35, 1.0 - age_min / 90.0)
        conf = min(1.8, 1.0 + 0.25 * max(0, getattr(ev, "confirmations", 1) - 1))
        dist = min_dist_to_polyline_m(ev.lat, ev.lon, coords)
        proximity = 1.0 + max(0.0, 1.0 - dist / 400.0)
        total += freshness * conf * proximity
    return total


def _is_better_route(
    current_route: Route,
    current_still: list,
    cand_route: Route | None,
    cand_still: list | None,
) -> bool:
    if cand_route is None or cand_still is None:
        return False
    if len(cand_still) < len(current_still):
        return True
    if len(cand_still) > len(current_still):
        return False
    if not current_still:
        if cand_route.duration_s < current_route.duration_s * 0.96:
            return True
        if abs(cand_route.duration_s - current_route.duration_s) <= max(30.0, current_route.duration_s * 0.04):
            return cand_route.distance_m < current_route.distance_m
        return False

    cur_risk = _route_risk_score(current_route.coords, current_still)
    cand_risk = _route_risk_score(cand_route.coords, cand_still)
    dist_ok = cand_route.distance_m <= max(current_route.distance_m * 1.9, current_route.distance_m + 3000.0)
    if cand_risk < cur_risk * 0.85 and dist_ok:
        return True

    cur_clear = _min_clearance_m(current_route.coords, current_still)
    cand_clear = _min_clearance_m(cand_route.coords, cand_still)
    if cand_clear >= cur_clear + 100.0 and dist_ok:
        return True
    if abs(cand_clear - cur_clear) < 30.0 and cand_route.duration_s < current_route.duration_s * 0.92:
        return True
    return False


async def _osrm_via_detour(http, origin, dest, base: Route, best_route: Route, best_still: list, all_events, radius_m: float) -> tuple[Route, list] | None:
    if not best_still:
        return None
    max_dist = max(base.distance_m * 2.8, base.distance_m + 4000.0)
    current_wps = [origin, dest]
    current_route = best_route
    current_still = best_still
    improved = False
    probe_sem = asyncio.Semaphore(4)

    for _step in range(3):
        if not current_still:
            break
        probe_list = []
        prioritized_still = sorted(
            current_still,
            key=lambda ev: -_route_risk_score(current_route.coords, [ev]),
        )
        for target in prioritized_still[:3]:
            for cand in _candidate_via_points_for_hit(origin, dest, current_route.coords, target, all_events, radius_m):
                wps = _insert_waypoint_ordered(current_wps, cand)
                probe_list.append(wps)
        if not probe_list:
            break

        async def probe(wps):
            async with probe_sem:
                try:
                    routes = await _osrm_points(http, wps, alternatives=False)
                    return wps, routes[0]
                except RouteError:
                    return wps, None

        results = await asyncio.gather(*(probe(wps) for wps in probe_list[:8]))
        step_best_wps = None
        step_best_route = current_route
        step_best_still = current_still

        for wps, cand_route in results:
            if cand_route is None or cand_route.distance_m > max_dist:
                continue
            cand_still = events_near(cand_route.coords, all_events, radius_m)
            if _is_better_route(step_best_route, step_best_still, cand_route, cand_still):
                step_best_wps = wps
                step_best_route = cand_route
                step_best_still = cand_still

        if step_best_wps is None:
            break
        current_wps = step_best_wps
        current_route = step_best_route
        current_still = step_best_still
        improved = True

    if not improved:
        return None
    return current_route, current_still


def events_near(coords, events, radius_m):
    return [e for e in events if min_dist_to_polyline_m(e.lat, e.lon, coords) <= radius_m]


def _pick_better(current_route: Route, current_still: list, cand_route: Route | None, cand_still: list | None) -> tuple[Route, list]:
    if _is_better_route(current_route, current_still, cand_route, cand_still):
        return cand_route, cand_still
    return current_route, current_still


async def build_route(http, origin, dest, events, radius_m=None) -> Result:
    radius_m = radius_m or config.AVOID_RADIUS_M
    try:
        routes = await _osrm(http, origin, dest, alternatives=bool(events))
    except RouteError:
        fallback_base = await _ors_basic_route(http, origin, dest)
        if fallback_base is None:
            raise
        routes = [fallback_base]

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
        ors_route = await _ors_avoid_route(
            http,
            origin,
            dest,
            events,
            radius_m,
            hits=best_still,
            baseline_coords=base.coords,
        )
        if ors_route is not None:
            ors_still = events_near(ors_route.coords, events, radius_m)
            best_route, best_still = _pick_better(best_route, best_still, ors_route, ors_still)

    if best_still:
        via_res = await _osrm_via_detour(http, origin, dest, base, best_route, best_still, events, radius_m)
        if via_res is not None:
            best_route, best_still = _pick_better(best_route, best_still, via_res[0], via_res[1])

    detoured = best_route is not base
    return Result(best_route, base, hits, best_still, detoured)
