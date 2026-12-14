import asyncio
import logging
import math
import re
import time
from bisect import bisect_left

import config

log = logging.getLogger("geo")

EARTH_R = 6371008.8
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
PELIAS_URL = "https://api.heigit.org/pelias/v1/search"
ARCGIS_URL = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
PHOTON_URL = "https://photon.komoot.io/api/"
USER_AGENT = "OdesaRouteBot/1.0 (personal-telegram-bot)"

COARSE_PELIAS_LAYERS = {"locality", "localadmin", "county", "macrocounty", "region", "macroregion", "country"}
COARSE_ARCGIS_TYPES = {"Locality", "Admin1", "Admin2", "Admin3", "Country", ""}

CASE_NORMALIZATIONS = (
    (r"\bпарк[ауе]?\b", "парк"),
    (r"\bсквер[ауе]?\b", "сквер"),
    (r"\bпривоз[ауе]?\b", "Привоз"),
    (r"\bвокзал[ауе]?\b", "вокзал"),
    (r"\bморвокзал[ауе]?\b", "морвокзал"),
    (r"\bаэропорт[ауе]?\b", "аэропорт"),
    (r"\bстадион[ауе]?\b", "стадион"),
    (r"\bрын(?:ок|ка|ку|ке)\b", "рынок"),
    (r"\bпляж[ауе]?\b", "пляж"),
    (r"\bмост[ауе]?\b", "мост"),
    (r"\bлестниц[ыуе]\b", "лестница"),
    (r"\bкиностуди[ию]\b", "киностудия"),
    (r"\bдвор(ец|ца|цу|це)\b", "дворец"),
    (r"\bтеатр[ауе]?\b", "театр"),
    (r"\bсад[ауе]?\b", "сад"),
    (r"\bпассаж[ауе]?\b", "пассаж"),
    (r"\bдюк[ауе]?\b", "Дюк"),
    (r"\bаркади[ию]\b", "Аркадия"),
    (r"\bланжерон[ауе]?\b", "Ланжерон"),
    (r"\bотрад[ыуе]\b", "Отрада"),
    (r"\bлузановк[иуе]\b", "Лузановка"),
    (r"\bмолдаванк[иуе]\b", "Молдаванка"),
    (r"\bпересып[иь]\b", "Пересыпь"),
    (r"\bсоборк[иуе]\b", "Соборка"),
    (r"\bулиц[ыуе]\b", "улица"),
    (r"\bпереул(?:ок|ка|ку|ке)\b", "переулок"),
    (r"\bпроспект[ауе]?\b", "проспект"),
    (r"\bбульвар[ауе]?\b", "бульвар"),
    (r"\bплощад[иь]\b", "площадь"),
    (r"\bдорог[иуе]\b", "дорога"),
)

ODESSA_LANDMARKS = {
    "потемкинская лестница": "Потьомкінські сходи",
    "потёмкинская лестница": "Потьомкінські сходи",
    "потемкинская": "Потьомкінські сходи",
    "потёмкинская": "Потьомкінські сходи",
    "дюк": "Пам'ятник Дюку де Рішельє",
    "памятник дюк": "Пам'ятник Дюку де Рішельє",
    "городской сад": "Міський сад",
    "горсад": "Міський сад",
    "оперный театр": "Одеський національний академічний театр опери та балету",
    "оперного театра": "Одеський національний академічний театр опери та балету",
    "оперный": "Одеський національний академічний театр опери та балету",
    "одесская киностудия": "Одеська кіностудія, Французький бульвар, 33",
    "киностудия": "Одеська кіностудія, Французький бульвар, 33",
    "жд вокзал": "Привокзальна площа, 2",
    "железнодорожный вокзал": "Привокзальна площа, 2",
    "одесса главная": "Привокзальна площа, 2",
    "морвокзал": "Морський вокзал, Приморська, 6",
    "морской вокзал": "Морський вокзал, Приморська, 6",
    "10 апреля": "Площа Десятого Квітня, проспект Шевченка",
    "площадь 10 апреля": "Площа Десятого Квітня, проспект Шевченка",
    "парк победы": "Дендропарк Перемоги",
    "парк шевченко": "Парк Шевченка",
    "парк горького": "Парк Горького, Космонавтів",
    "парк марка твена": "Парк Горького, Космонавтів",
    "греческий парк": "Грецький парк",
    "стамбульский парк": "Стамбульський парк",
    "ланжерон": "Пляж Ланжерон",
    "пляж ланжерон": "Пляж Ланжерон",
    "отрада": "пляж Відрада",
    "пляж отрада": "пляж Відрада",
    "соборка": "Соборна площа",
    "соборная площадь": "Соборна площа",
    "пересыпский мост": "Пересипський міст",
    "аэропорт": "Аеропорт Одеса",
    "поскот": "Селище Котовського",
    "поселок котовского": "Селище Котовського",
    "посёлок котовского": "Селище Котовського",
}

QUERY_GENERIC_WORDS = {
    "одеса",
    "одесса",
    "odesa",
    "odessa",
    "одесская",
    "одесский",
    "одеська",
    "одеський",
    "город",
    "улица",
    "вулиця",
    "переулок",
    "провулок",
    "проспект",
    "бульвар",
    "площадь",
    "площа",
    "дорога",
    "проезд",
    "линия",
    "памятник",
    "пам",
    "имени",
    "імені",
    "им",
    "ім",
    "парк",
    "сквер",
    "вокзал",
    "стадион",
    "стадіон",
    "пляж",
    "мост",
    "міст",
    "театр",
    "лестница",
    "сходи",
    "рынок",
    "ринок",
    "сад",
    "дворец",
    "палац",
}

PLACE_TYPE_GROUPS = (
    ({"парк", "парка", "парку", "парке"}, ("парк", "park")),
    ({"сквер", "сквера", "скверу", "сквере"}, ("сквер", "square")),
    ({"вокзал", "вокзала", "вокзалу", "вокзале"}, ("вокзал", "station")),
    ({"стадион", "стадиона", "стадіон", "стадіона", "стадиону"}, ("стадіон", "стадион", "stadium")),
    ({"пляж", "пляжа", "пляжу", "пляже"}, ("пляж", "beach")),
    ({"мост", "моста", "мосту", "міст"}, ("міст", "мост", "bridge")),
    ({"театр", "театра", "театру"}, ("театр", "theater", "theatre")),
)

_nominatim_lock = asyncio.Lock()
_last_nominatim_ts = 0.0
_nominatim_blocked_until = 0.0
_nominatim_last_block_code = 0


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
    return haversine_m(lat, lon, config.CITY_LAT, config.CITY_LON) <= config.CITY_RADIUS_KM * 1000


def _normalize_ru_cases(q: str) -> str:
    s = q
    for pattern, repl in CASE_NORMALIZATIONS:
        s = re.sub(pattern, repl, s, flags=re.IGNORECASE)
    return s


def _apply_landmark_alias(q: str) -> str:
    if config.CITY_NAME.lower() not in {"одеса", "одесса", "odesa"}:
        return q
    clean = " ".join(q.split())
    stripped = re.sub(r",?\s*(?:одеса|одесса|odesa)\s*$", "", clean, flags=re.IGNORECASE).strip()
    uk_like = stripped.replace("ё", "е")
    for key in (stripped.lower(), uk_like.lower()):
        if key in ODESSA_LANDMARKS:
            return ODESSA_LANDMARKS[key]
    return q


def _fold_cyrillic(text: str) -> str:
    table = str.maketrans({"і": "и", "ї": "и", "ы": "и", "є": "е", "э": "е", "ё": "е", "ґ": "г"})
    return (text or "").lower().translate(table)


def _place_type_matches(query: str, label: str) -> bool:
    tokens = re.findall(r"[а-яёіїєґa-z0-9]+", (query or "").lower())
    token_set = set(tokens)
    low_label = (label or "").lower()
    matched_triggers: set[str] = set()
    for triggers, required_terms in PLACE_TYPE_GROUPS:
        hit = token_set & triggers
        if hit:
            if not any(term in low_label for term in required_terms):
                return False
            matched_triggers |= hit
    stop = matched_triggers | QUERY_GENERIC_WORDS
    core_words = [t for t in tokens if len(t) >= 4 and not t.isdigit() and t not in stop]
    if core_words:
        folded_label = _fold_cyrillic(low_label)
        if not any(_fold_cyrillic(w)[:4] in folded_label for w in core_words):
            return False
    return True


def _ru_to_uk_query(q: str) -> str:
    s = _normalize_ru_cases(q)
    s = re.sub(r"\b(?:улица|ул\.?)\b", "вулиця", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:переулок|пер\.?)\b", "провулок", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:площадь|пл\.?)\b", "площа", s, flags=re.IGNORECASE)
    s = re.sub(r"\bмост\b", "міст", s, flags=re.IGNORECASE)
    s = re.sub(r"\bлестница\b", "сходи", s, flags=re.IGNORECASE)
    s = re.sub(r"\bкиностудия\b", "кіностудія", s, flags=re.IGNORECASE)
    s = re.sub(r"\bапреля\b", "Квітня", s, flags=re.IGNORECASE)
    s = re.sub(r"\bпобеды\b", "Перемоги", s, flags=re.IGNORECASE)
    s = re.sub(r"\bШевченко\b", "Шевченка", s, flags=re.IGNORECASE)
    s = re.sub(r"\bФранко\b", "Франка", s, flags=re.IGNORECASE)
    s = re.sub(r"цк(?:ая|ой|ую|ого)\b", "цька", s, flags=re.IGNORECASE)
    s = re.sub(r"цкий\b", "цький", s, flags=re.IGNORECASE)
    s = re.sub(r"ск(?:ая|ой|ую|ого)\b", "ська", s, flags=re.IGNORECASE)
    s = re.sub(r"ский\b", "ський", s, flags=re.IGNORECASE)
    s = re.sub(r"н(?:ая|ую)\b", "на", s, flags=re.IGNORECASE)
    s = re.sub(r"ный\b", "ний", s, flags=re.IGNORECASE)
    return s


async def _nominatim_search(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    global _last_nominatim_ts, _nominatim_blocked_until, _nominatim_last_block_code
    now = time.monotonic()
    if now < _nominatim_blocked_until:
        return None, f"Nominatim: HTTP {_nominatim_last_block_code} (пауза)"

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
            r = await http.get(GEOCODE_URL, params=params, headers=headers, timeout=12)
            _last_nominatim_ts = time.monotonic()
        if r.status_code != 200:
            if r.status_code in {403, 429, 629}:
                _nominatim_blocked_until = time.monotonic() + 300.0
                _nominatim_last_block_code = r.status_code
            return None, f"Nominatim: HTTP {r.status_code}"
        feats = r.json() or []
    except Exception as exc:
        return None, f"Nominatim: {type(exc).__name__}"
    if not feats:
        return None, "Nominatim: пусто"
    typed_feats = [item for item in feats if _place_type_matches(q, item.get("display_name", ""))]
    if not typed_feats:
        return None, "Nominatim: не найдено точно"
    f = min(
        typed_feats,
        key=lambda item: haversine_m(float(item["lat"]), float(item["lon"]), config.CITY_LAT, config.CITY_LON),
    )
    lat, lon = float(f["lat"]), float(f["lon"])
    if not _in_city_bounds(lat, lon):
        return None, "Nominatim: далеко от города"
    return (lat, lon, f.get("display_name", q)), ""


async def _pelias_once(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    params = {
        "text": q,
        "focus.point.lat": config.CITY_LAT,
        "focus.point.lon": config.CITY_LON,
        "boundary.country": "UA",
        "size": 5,
    }
    headers = {"Authorization": config.ORS_API_KEY}
    try:
        r = await http.get(PELIAS_URL, params=params, headers=headers, timeout=12)
        if r.status_code != 200:
            return None, f"Pelias: HTTP {r.status_code}"
        feats = (r.json() or {}).get("features") or []
    except Exception as exc:
        return None, f"Pelias: {type(exc).__name__}"
    if not feats:
        return None, "Pelias: пусто"
    for feat in feats:
        props = feat.get("properties") or {}
        if str(props.get("layer") or "").lower() in COARSE_PELIAS_LAYERS:
            continue
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not _in_city_bounds(lat, lon):
            continue
        label = props.get("label") or props.get("name") or q
        if not _place_type_matches(q, label):
            continue
        return (lat, lon, label), ""
    return None, "Pelias: не найдено точно"


async def _pelias_search(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    if not config.ORS_API_KEY:
        return None, "Pelias: нет ключа"
    res, err = await _pelias_once(http, q)
    if res is not None:
        return res, ""
    uk_q = _ru_to_uk_query(q)
    if uk_q != q:
        res_uk, _ = await _pelias_once(http, uk_q)
        if res_uk is not None:
            return res_uk, ""
    return None, err


async def _arcgis_once(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    params = {
        "SingleLine": q,
        "location": f"{config.CITY_LON},{config.CITY_LAT}",
        "outFields": "Addr_type",
        "f": "json",
        "maxLocations": 5,
        "countryCode": "UKR",
    }
    try:
        r = await http.get(ARCGIS_URL, params=params, timeout=12)
        if r.status_code != 200:
            return None, f"ArcGIS: HTTP {r.status_code}"
        cands = (r.json() or {}).get("candidates") or []
    except Exception as exc:
        return None, f"ArcGIS: {type(exc).__name__}"
    if not cands:
        return None, "ArcGIS: пусто"
    for cand in cands:
        score = float(cand.get("score") or 0)
        addr_type = str((cand.get("attributes") or {}).get("Addr_type") or "")
        if score < 80 or addr_type in COARSE_ARCGIS_TYPES:
            continue
        loc = cand.get("location") or {}
        if "x" not in loc or "y" not in loc:
            continue
        lat, lon = float(loc["y"]), float(loc["x"])
        if not _in_city_bounds(lat, lon):
            continue
        label = cand.get("address") or q
        if not _place_type_matches(q, label):
            continue
        return (lat, lon, label), ""
    return None, "ArcGIS: не найдено точно"


async def _arcgis_search(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    res, err = await _arcgis_once(http, q)
    if res is not None:
        return res, ""
    uk_q = _ru_to_uk_query(q)
    if uk_q != q:
        res_uk, _ = await _arcgis_once(http, uk_q)
        if res_uk is not None:
            return res_uk, ""
    return None, err


async def _photon_once(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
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
        if not _place_type_matches(q, label):
            continue
        return (lat, lon, label), ""
    return None, "Photon: далеко от города"


async def _photon_search(http, q: str) -> tuple[tuple[float, float, str] | None, str]:
    res, err = await _photon_once(http, q)
    if res is not None:
        return res, ""
    uk_q = _ru_to_uk_query(q)
    if uk_q != q:
        res_uk, _ = await _photon_once(http, uk_q)
        if res_uk is not None:
            return res_uk, ""
    return None, err


async def geocode_detailed(http, text, cache) -> tuple[tuple[float, float, str] | None, str]:
    q = _apply_landmark_alias(_normalize_ru_cases((text or "").strip()))
    if not q:
        return None, "пустой запрос"
    if config.CITY_NAME.lower() not in q.lower():
        q = f"{q}, {config.CITY_NAME}"
    key = q.lower()
    if key in cache:
        return cache[key], ""

    errors = []
    for search_fn in (_nominatim_search, _pelias_search, _arcgis_search, _photon_search):
        res, err = await search_fn(http, q)
        if res is not None:
            cache[key] = res
            return res, ""
        errors.append(err)

    reason = "; ".join(errors)
    log.warning("geocode failed for %r: %s", q, reason)
    return None, reason


async def geocode(http, text, cache):
    res, _ = await geocode_detailed(http, text, cache)
    return res
