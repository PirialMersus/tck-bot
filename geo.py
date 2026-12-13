"""Геометрия и геокодинг (OpenRouteService / Pelias)."""
import math
from bisect import bisect_left

import config

EARTH_R = 6371008.8
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def circle_ring(lat, lon, radius_m, n=16):
    """Замкнутое кольцо [[lon, lat], ...] — многоугольник, приближающий круг."""
    ring = []
    kx = 111320 * math.cos(math.radians(lat))
    for i in range(n):
        a = 2 * math.pi * i / n
        ring.append([lon + radius_m * math.sin(a) / kx, lat + radius_m * math.cos(a) / 110540])
    ring.append(ring[0])
    return ring


def _point_segment_m(plat, plon, alat, alon, blat, blon) -> float:
    kx, ky = 111320 * math.cos(math.radians(plat)), 110540
    ax, ay = (alon - plon) * kx, (alat - plat) * ky
    bx, by = (blon - plon) * kx, (blat - plat) * ky
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 == 0:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / length2))
    return math.hypot(ax + t * dx, ay + t * dy)


def min_dist_to_polyline_m(lat, lon, coords) -> float:
    """Расстояние от точки до ломаной; coords = [[lon, lat], ...]."""
    best = float("inf")
    for (lo1, la1), (lo2, la2) in zip(coords, coords[1:]):
        best = min(best, _point_segment_m(lat, lon, la1, lo1, la2, lo2))
    return best


def sample_points(coords, n):
    """n точек вдоль маршрута через равные расстояния (без концов) -> [(lat, lon)]."""
    if len(coords) < 2 or n <= 0:
        return []
    cum = [0.0]
    for (lo1, la1), (lo2, la2) in zip(coords, coords[1:]):
        cum.append(cum[-1] + haversine_m(la1, lo1, la2, lo2))
    total = cum[-1]
    if total == 0:
        return []
    out = []
    for i in range(1, n + 1):
        target = total * i / (n + 1)
        j = max(1, min(bisect_left(cum, target), len(coords) - 1))
        seg = cum[j] - cum[j - 1]
        t = (target - cum[j - 1]) / seg if seg else 0.0
        (lo1, la1), (lo2, la2) = coords[j - 1], coords[j]
        out.append((la1 + (la2 - la1) * t, lo1 + (lo2 - lo1) * t))
    return out


async def geocode(http, text, cache):
    """Возвращает (lat, lon, label) или None. Ищет рядом с городом."""
    q = (text or "").strip()
    if not q:
        return None
    if config.CITY_NAME.lower() not in q.lower():
        q = f"{q}, {config.CITY_NAME}"
    key = q.lower()
    if key in cache:
        return cache[key]
    dlat = config.CITY_RADIUS_KM / 111.0
    dlon = config.CITY_RADIUS_KM / (111.0 * math.cos(math.radians(config.CITY_LAT)))
    params = {
        "q": q,
        "format": "json",
        "limit": 5,
        "countrycodes": "ua",
        "viewbox": f"{config.CITY_LON - dlon},{config.CITY_LAT + dlat},{config.CITY_LON + dlon},{config.CITY_LAT - dlat}",
        "bounded": 1,
    }
    headers = {"User-Agent": "route-bot/1.0"}
    try:
        r = await http.get(GEOCODE_URL, params=params, headers=headers, timeout=15)
        if r.status_code != 200:
            return None
        feats = r.json() or []
    except Exception:
        return None
    if not feats:
        return None
    f = min(
        feats,
        key=lambda item: haversine_m(float(item["lat"]), float(item["lon"]), config.CITY_LAT, config.CITY_LON),
    )
    lat, lon = float(f["lat"]), float(f["lon"])
    if haversine_m(lat, lon, config.CITY_LAT, config.CITY_LON) > config.CITY_RADIUS_KM * 1500:
        return None
    result = (lat, lon, f.get("display_name", q))
    cache[key] = result
    return result
