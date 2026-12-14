import asyncio
import logging
import math
import time
from bisect import bisect_left

import config

log = logging.getLogger("geo")

EARTH_R = 6371008.8
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_URL = "https://photon.komoot.io/api/"
USER_AGENT = "OdesaRouteBot/1.0 (personal-telegram-bot)"

_nominatim_lock = asyncio.Lock()
_last_nominatim_ts = 0.0


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def circle_ring(lat, lon, radius_m, n=16):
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
    best = float("inf")
    for (lo1, la1), (lo2, la2) in zip(coords, coords[1:]):
        best = min(best, _point_segment_m(lat, lon, la1, lo1, la2, lo2))
    return best


def sample_points(coords, n):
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


def _in_city_bounds(lat: float, lon: float) -> bool:
    return haversine_m(lat, lon, config.CITY_LAT, config.CITY_LON) <= config.CITY_RADIUS_KM * 1500


async def _nominatim_search(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    global _last_nominatim_ts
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
    headers = {"User-Agent": USER_AGENT}
    try:
        async with _nominatim_lock:
            wait = 1.05 - (time.monotonic() - _last_nominatim_ts)
            if wait > 0:
                await asyncio.sleep(wait)
            r = await http.get(GEOCODE_URL, params=params, headers=headers, timeout=15)
            _last_nominatim_ts = time.monotonic()
        if r.status_code != 200:
            return None, f"Nominatim: HTTP {r.status_code}"
        feats = r.json() or []
    except Exception as exc:
        return None, f"Nominatim: {type(exc).__name__}"
    if not feats:
        return None, "Nominatim: пусто"
    f = min(
        feats,
        key=lambda item: haversine_m(float(item["lat"]), float(item["lon"]), config.CITY_LAT, config.CITY_LON),
    )
    lat, lon = float(f["lat"]), float(f["lon"])
    if not _in_city_bounds(lat, lon):
        return None, "Nominatim: далеко от города"
    return (lat, lon, f.get("display_name", q)), ""


async def _photon_search(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    params = {
        "q": q,
        "lat": config.CITY_LAT,
        "lon": config.CITY_LON,
        "limit": 5,
    }
    headers = {"User-Agent": USER_AGENT}
    try:
        r = await http.get(PHOTON_URL, params=params, headers=headers, timeout=12)
        if r.status_code != 200:
            return None, f"Photon: HTTP {r.status_code}"
        data = r.json() or {}
        feats = data.get("features") or []
    except Exception as exc:
        return None, f"Photon: {type(exc).__name__}"
    if not feats:
        return None, "Photon: пусто"
    for feat in feats:
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not _in_city_bounds(lat, lon):
            continue
        props = feat.get("properties") or {}
        label_parts = [props.get("name"), props.get("street"), props.get("housenumber"), props.get("city")]
        label = ", ".join(str(p) for p in label_parts if p) or q
        return (lat, lon, label), ""
    return None, "Photon: далеко от города"


async def geocode_detailed(http, text, cache) -> tuple[tuple[float, float, str] | None, str]:
    q = (text or "").strip()
    if not q:
        return None, "пустой запрос"
    if config.CITY_NAME.lower() not in q.lower():
        q = f"{q}, {config.CITY_NAME}"
    key = q.lower()
    if key in cache:
        return cache[key], ""

    res, err_nom = await _nominatim_search(http, q)
    if res is not None:
        cache[key] = res
        return res, ""

    res_ph, err_ph = await _photon_search(http, q)
    if res_ph is not None:
        cache[key] = res_ph
        return res_ph, ""

    reason = f"{err_nom}; {err_ph}"
    log.warning("geocode failed for %r: %s", q, reason)
    return None, reason


async def geocode(http, text, cache):
    res, _ = await geocode_detailed(http, text, cache)
    return res
