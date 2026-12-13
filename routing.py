"""Маршрут с обходом зон (OpenRouteService, avoid_polygons)."""
from dataclasses import dataclass

import config
from geo import circle_ring, haversine_m, min_dist_to_polyline_m

OSRM_URL = "https://router.project-osrm.org/route/v1/driving"


class RouteError(Exception):
    pass


@dataclass
class Route:
    distance_m: float
    duration_s: float
    coords: list  # [[lon, lat], ...]


@dataclass
class Result:
    route: Route
    baseline: Route
    hits: list  # отметки на самом коротком маршруте
    still: list  # отметки, которые остались рядом с итоговым маршрутом
    detoured: bool


async def _osrm(http, origin, dest, alternatives: bool = False) -> list[Route]:
    url = f"{OSRM_URL}/{origin[1]},{origin[0]};{dest[1]},{dest[0]}"
    params = {
        "overview": "full",
        "geometries": "geojson",
        "alternatives": "3" if alternatives else "false",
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


def events_near(coords, events, radius_m):
    return [e for e in events if min_dist_to_polyline_m(e.lat, e.lon, coords) <= radius_m]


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
        if len(still) < len(best_still):
            best_route = alt
            best_still = still
    detoured = best_route is not base
    return Result(best_route, base, hits, best_still, detoured)
