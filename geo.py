import asyncio
import logging
import math
import re
import time
from bisect import bisect_left
from collections import OrderedDict

import config

log = logging.getLogger("geo")

EARTH_R = 6371008.8
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
PELIAS_URL = "https://api.heigit.org/pelias/v1/search"
ARCGIS_URL = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
ARCGIS_REVERSE_URL = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/reverseGeocode"
PHOTON_URL = "https://photon.komoot.io/api/"
PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse"
USER_AGENT = "OdesaRouteBot/2.0 (personal-telegram-bot)"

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
    "думская площадь": "Біржова площа",
    "думская": "Біржова площа",
}

ODESSA_RENAMED_STREETS = (
    (r"\bекатерининск(?:ая|ой|ую)\s+площад[иь]\b", "Європейська площа"),
    (r"\bкатерининськ(?:а|ої|у)\s+площ[аіу]\b", "Європейська площа"),
    (r"\bекатерининск(?:ая|ой|ую)\b", "Європейська"),
    (r"\bкатерининськ(?:а|ої|у)\b", "Європейська"),
    (r"\bпушкинск(?:ая|ой|ую)\b", "Італійська"),
    (r"\bпушкінськ(?:а|ої|у)\b", "Італійська"),
    (r"\bжуковск(?:ого|ому)\b", "Святослава Караванського"),
    (r"\bжуковськ(?:ого|ому)\b", "Святослава Караванського"),
    (r"\bбунин[ауе]?\b", "Політехнічна"),
    (r"\bбунін[ауе]?\b", "Політехнічна"),
    (r"\b(?:проспект(?:е|а|у)?\s+)?гагарин[ауе]?\b", "проспект Лесі Українки"),
    (r"\b(?:проспект[іу]?\s+)?гагарін[ауе]?\b", "проспект Лесі Українки"),
    (r"\bднепропетровск(?:ая|ой)\s+дорог[аиуе]?\b", "вулиця Семена Палія"),
    (r"\bднепродорог[аиуе]?\b", "вулиця Семена Палія"),
    (r"\bдніпропетровськ(?:а|ої)\s+дорог[аиуе]?\b", "вулиця Семена Палія"),
    (r"\b(?:проспект(?:е|а|у)?\s+)?добровольск(?:ого|ому)\b", "проспект Володимира Великого"),
    (r"\b(?:проспект[іу]?\s+)?добровольськ(?:ого|ому)\b", "проспект Володимира Великого"),
    (r"\b(?:проспект(?:е|а|у)?\s+)?маршала\s+жукова\b", "проспект Небесної Сотні"),
    (r"\b(?:проспект(?:е|а|у)?\s+)?академика\s+глушко\b", "проспект Князя Ярослава Мудрого"),
    (r"\bглушко\b", "проспект Князя Ярослава Мудрого"),
    (r"\bильфа\s+и\s+петрова\b", "вулиця Сім'ї Глодан"),
    (r"\bільфа\s+[іта]\s+петрова\b", "вулиця Сім'ї Глодан"),
    (r"\b(?:генерала\s+)?бочаров[ауе]?\b", "Героїв Оборони Одеси"),
    (r"\bвысот?цк(?:ого|ому)\b", "Ярослава Баїса"),
    (r"\bвисоцьк(?:ого|ому)\b", "Ярослава Баїса"),
    (r"\bзатонск(?:ого|ому)\b", "Давида Ойстраха"),
    (r"\bзатонськ(?:ого|ому)\b", "Давида Ойстраха"),
    (r"\bпаустовск(?:ого|ому)\b", "28-ї Бригади"),
    (r"\bпаустовськ(?:ого|ому)\b", "28-ї Бригади"),
    (r"\bмахачкалинск(?:ая|ой|ую)\b", "Віталія Блажка"),
    (r"\bалександровск(?:ий|ого|ом)\s+проспект(?:е|а|у)?\b", "проспект Українських Героїв"),
    (r"\bолександрівськ(?:ий|ого)\s+проспект[іу]?\b", "проспект Українських Героїв"),
    (r"\bлейтенанта\s+шмидта\b", "Олександра Станкова"),
    (r"\b25[- ]?[йя]?\s+чапаевской\s+дивизии\b", "Інглезі"),
    (r"\bчапаевск(?:ая|ой)\b", "Інглезі"),
)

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
_reverse_cache: dict[tuple[float, float], str] = {}

_provider_cooldowns: dict[str, float] = {}
CACHE_STATS = {"hits": 0, "misses": 0, "negative_hits": 0}
PROVIDER_STATS: dict[str, dict[str, int]] = {
    "nominatim": {"ok": 0, "err": 0, "rate_limit": 0},
    "pelias": {"ok": 0, "err": 0, "rate_limit": 0},
    "arcgis": {"ok": 0, "err": 0, "rate_limit": 0},
    "photon": {"ok": 0, "err": 0, "rate_limit": 0},
}


class GeocodeMemoryCache:
    def __init__(self, max_size: int = 2000, ttl_seconds: float = 7 * 86400, negative_ttl_seconds: float = 1200.0):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self.negative_ttl_seconds = negative_ttl_seconds
        self._items: OrderedDict[str, tuple[tuple[float, float, str] | None, float]] = OrderedDict()

    def get_entry(self, key: str, now: float | None = None) -> tuple[bool, tuple[float, float, str] | None]:
        now = now if now is not None else time.time()
        entry = self._items.get(key)
        if entry is None:
            return False, None
        val, expires_at = entry
        if expires_at < now:
            self._items.pop(key, None)
            return False, None
        self._items.move_to_end(key)
        return True, val

    def set_entry(self, key: str, value: tuple[float, float, str] | None, now: float | None = None):
        now = now if now is not None else time.time()
        ttl = self.negative_ttl_seconds if value is None else self.ttl_seconds
        self._items[key] = (value, now + ttl)
        self._items.move_to_end(key)
        while len(self._items) > self.max_size:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)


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


def select_detour_waypoints(
    origin: tuple[float, float],
    dest: tuple[float, float],
    route_coords: list,
    baseline_coords: list | None = None,
    max_points: int = 3,
) -> list[tuple[float, float]]:
    if len(route_coords) < 3 or max_points <= 0:
        return []
    ref_line = baseline_coords if (baseline_coords and len(baseline_coords) >= 2) else [[origin[1], origin[0]], [dest[1], dest[0]]]

    scored: list[tuple[float, int, tuple[float, float]]] = []
    step = max(1, len(route_coords) // 120)
    for idx in range(1, len(route_coords) - 1, step):
        lo, la = route_coords[idx]
        if haversine_m(la, lo, origin[0], origin[1]) < 450 or haversine_m(la, lo, dest[0], dest[1]) < 450:
            continue
        deviation = min_dist_to_polyline_m(la, lo, ref_line)
        if deviation >= 140.0:
            scored.append((deviation, idx, (la, lo)))

    if not scored:
        return sample_points(route_coords, 1) if haversine_m(origin[0], origin[1], dest[0], dest[1]) > 1500 else []

    scored.sort(key=lambda item: -item[0])
    chosen: list[tuple[int, tuple[float, float]]] = []
    for _, idx, pt in scored:
        if all(haversine_m(pt[0], pt[1], c_pt[0], c_pt[1]) >= 750.0 for _, c_pt in chosen):
            chosen.append((idx, pt))
            if len(chosen) >= max_points:
                break

    chosen.sort(key=lambda item: item[0])
    return [pt for _, pt in chosen]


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


def _apply_street_renames(q: str) -> str:
    if config.CITY_NAME.lower() not in {"одеса", "одесса", "odesa"}:
        return q
    s = q
    for pattern, repl in ODESSA_RENAMED_STREETS:
        s = re.sub(pattern, repl, s, flags=re.IGNORECASE)
    return s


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


def _record_provider_ok(name: str):
    PROVIDER_STATS[name]["ok"] += 1
    _provider_cooldowns.pop(name, None)


def _record_provider_error(name: str, status_code: int | None = None):
    PROVIDER_STATS[name]["err"] += 1
    if status_code in {403, 429, 502, 503, 504, 629}:
        if status_code in {429, 629}:
            PROVIDER_STATS[name]["rate_limit"] += 1
        _provider_cooldowns[name] = time.monotonic() + 120.0


def _provider_on_cooldown(name: str) -> bool:
    until = _provider_cooldowns.get(name, 0.0)
    return time.monotonic() < until


async def _nominatim_search(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
    global _last_nominatim_ts, _nominatim_blocked_until, _nominatim_last_block_code
    now = time.monotonic()
    if now < _nominatim_blocked_until:
        return None, f"Nominatim: HTTP {_nominatim_last_block_code} (пауза)", True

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
            now_locked = time.monotonic()
            if now_locked < _nominatim_blocked_until:
                return None, f"Nominatim: HTTP {_nominatim_last_block_code} (пауза)", True
            slot_ts = max(now_locked, _last_nominatim_ts + 1.05)
            wait = slot_ts - now_locked
            _last_nominatim_ts = slot_ts

        if wait > 0:
            await asyncio.sleep(wait)
        r = await http.get(GEOCODE_URL, params=params, headers=headers, timeout=12)
        if r.status_code != 200:
            _record_provider_error("nominatim", r.status_code)
            if r.status_code in {403, 429, 629}:
                _nominatim_blocked_until = time.monotonic() + 300.0
                _nominatim_last_block_code = r.status_code
            return None, f"Nominatim: HTTP {r.status_code}", True
        feats = r.json() or []
    except Exception as exc:
        _record_provider_error("nominatim")
        return None, f"Nominatim: {type(exc).__name__}", True
    if not feats:
        return None, "Nominatim: пусто", False
    typed_feats = [item for item in feats if _place_type_matches(q, item.get("display_name", ""))]
    if not typed_feats:
        return None, "Nominatim: не найдено точно", False
    f = min(
        typed_feats,
        key=lambda item: haversine_m(float(item["lat"]), float(item["lon"]), config.CITY_LAT, config.CITY_LON),
    )
    lat, lon = float(f["lat"]), float(f["lon"])
    if not _in_city_bounds(lat, lon):
        return None, "Nominatim: далеко от города", False
    _record_provider_ok("nominatim")
    return (lat, lon, f.get("display_name", q)), "", False


async def _pelias_once(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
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
            _record_provider_error("pelias", r.status_code)
            return None, f"Pelias: HTTP {r.status_code}", True
        feats = (r.json() or {}).get("features") or []
    except Exception as exc:
        _record_provider_error("pelias")
        return None, f"Pelias: {type(exc).__name__}", True
    if not feats:
        return None, "Pelias: пусто", False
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
        _record_provider_ok("pelias")
        return (lat, lon, label), "", False
    return None, "Pelias: не найдено точно", False


async def _pelias_search(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
    if not config.ORS_API_KEY:
        return None, "Pelias: нет ключа", False
    if _provider_on_cooldown("pelias"):
        return None, "Pelias: пауза", True
    res, err, transient = await _pelias_once(http, q)
    if res is not None:
        return res, "", False
    if not transient:
        uk_q = _ru_to_uk_query(q)
        if uk_q != q:
            res_uk, _, transient_uk = await _pelias_once(http, uk_q)
            if res_uk is not None:
                return res_uk, "", False
            transient = transient or transient_uk
    return None, err, transient


async def _arcgis_once(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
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
            _record_provider_error("arcgis", r.status_code)
            return None, f"ArcGIS: HTTP {r.status_code}", True
        cands = (r.json() or {}).get("candidates") or []
    except Exception as exc:
        _record_provider_error("arcgis")
        return None, f"ArcGIS: {type(exc).__name__}", True
    if not cands:
        return None, "ArcGIS: пусто", False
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
        _record_provider_ok("arcgis")
        return (lat, lon, label), "", False
    return None, "ArcGIS: не найдено точно", False


async def _arcgis_search(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
    if _provider_on_cooldown("arcgis"):
        return None, "ArcGIS: пауза", True
    res, err, transient = await _arcgis_once(http, q)
    if res is not None:
        return res, "", False
    if not transient:
        uk_q = _ru_to_uk_query(q)
        if uk_q != q:
            res_uk, _, transient_uk = await _arcgis_once(http, uk_q)
            if res_uk is not None:
                return res_uk, "", False
            transient = transient or transient_uk
    return None, err, transient


async def _photon_once(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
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
            _record_provider_error("photon", r.status_code)
            return None, f"Photon: HTTP {r.status_code}", True
        data = r.json() or {}
        feats = data.get("features") or []
    except Exception as exc:
        _record_provider_error("photon")
        return None, f"Photon: {type(exc).__name__}", True
    if not feats:
        return None, "Photon: пусто", False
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
        _record_provider_ok("photon")
        return (lat, lon, label), "", False
    return None, "Photon: далеко от города", False


async def _photon_search(http, q: str) -> tuple[tuple[float, float, str] | None, str, bool]:
    if _provider_on_cooldown("photon"):
        return None, "Photon: пауза", True
    res, err, transient = await _photon_once(http, q)
    if res is not None:
        return res, "", False
    if not transient:
        uk_q = _ru_to_uk_query(q)
        if uk_q != q:
            res_uk, _, transient_uk = await _photon_once(http, uk_q)
            if res_uk is not None:
                return res_uk, "", False
            transient = transient or transient_uk
    return None, err, transient


def _cache_get(cache, key: str) -> tuple[bool, tuple[float, float, str] | None]:
    if cache is None:
        return False, None
    if isinstance(cache, GeocodeMemoryCache):
        return cache.get_entry(key)
    if key in cache:
        return True, cache[key]
    return False, None


def _cache_set(cache, key: str, value: tuple[float, float, str] | None):
    if cache is None:
        return
    if isinstance(cache, GeocodeMemoryCache):
        cache.set_entry(key, value)
    elif value is not None:
        cache[key] = value


def _provider_order():
    if config.ORS_API_KEY:
        return (_pelias_search, _photon_search, _arcgis_search, _nominatim_search)
    return (_photon_search, _arcgis_search, _nominatim_search, _pelias_search)


async def geocode_detailed(http, text, cache, storage=None) -> tuple[tuple[float, float, str] | None, str]:
    raw_clean = _normalize_ru_cases((text or "").strip())
    if not raw_clean:
        return None, "пустой запрос"

    renamed = _apply_street_renames(raw_clean)
    primary = _apply_landmark_alias(renamed)
    if config.CITY_NAME.lower() not in primary.lower():
        primary = f"{primary}, {config.CITY_NAME}"

    key = primary.lower()
    found_mem, mem_val = _cache_get(cache, key)
    if found_mem:
        CACHE_STATS["hits"] += 1
        if mem_val is None:
            CACHE_STATS["negative_hits"] += 1
            return None, "не найдено (кэш)"
        return mem_val, ""

    if storage is not None:
        found_db, db_val = await storage.get_geocode_cache(key)
        if found_db:
            CACHE_STATS["hits"] += 1
            _cache_set(cache, key, db_val)
            if db_val is None:
                CACHE_STATS["negative_hits"] += 1
                return None, "не найдено (кэш)"
            return db_val, ""

    CACHE_STATS["misses"] += 1
    candidates = [primary]
    fallback_old = _apply_landmark_alias(raw_clean)
    if config.CITY_NAME.lower() not in fallback_old.lower():
        fallback_old = f"{fallback_old}, {config.CITY_NAME}"
    if fallback_old.lower() != key:
        candidates.append(fallback_old)

    errors = []
    any_transient = False
    for cand_query in candidates:
        for search_fn in _provider_order():
            res, err, transient = await search_fn(http, cand_query)
            if res is not None:
                _cache_set(cache, key, res)
                if storage is not None:
                    await storage.set_geocode_cache(
                        key,
                        res,
                        ttl_seconds=config.GEOCODE_CACHE_TTL_HOURS * 3600,
                        max_entries=config.GEOCODE_CACHE_MAX_SIZE,
                    )
                return res, ""
            if cand_query == primary:
                errors.append(err)
            any_transient = any_transient or transient

    if not any_transient:
        _cache_set(cache, key, None)
        if storage is not None:
            await storage.set_geocode_cache(
                key,
                None,
                ttl_seconds=1200.0,
                max_entries=config.GEOCODE_CACHE_MAX_SIZE,
            )

    reason = "; ".join(errors)
    log.warning("geocode failed for %r: %s", primary, reason)
    return None, reason


async def geocode(http, text, cache, storage=None):
    res, _ = await geocode_detailed(http, text, cache, storage=storage)
    return res


def short_place_label(label: str, fallback: str = "") -> str:
    raw = " ".join((label or "").split()).strip()
    if not raw:
        return fallback
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    skip_words = (
        "україна",
        "украина",
        "ukraine",
        "область",
        "обл.",
        "район",
        "р-н",
        "міська громада",
        "громада",
        "одеса",
        "одесса",
        "odesa",
        "odessa",
    )
    filtered = []
    for part in parts:
        low = part.lower()
        if re.fullmatch(r"\d{5}", low):
            continue
        if any(word == low or (word in low and word in {"україна", "украина", "ukraine", "область", "район", "громада"}) for word in skip_words):
            continue
        if low in {"одеса", "одесса", "odesa", "odessa"} and filtered:
            continue
        filtered.append(part)
    chosen = filtered if filtered else parts
    if len(chosen) >= 2 and (len(chosen[0]) <= 6 or chosen[0].isdigit() or chosen[1].isdigit() or re.match(r"^\d+[а-яa-z/-]*$", chosen[1], re.IGNORECASE)):
        if chosen[0].isdigit() or re.match(r"^\d+[а-яa-z/-]*$", chosen[0], re.IGNORECASE):
            return f"{chosen[1]}, {chosen[0]}"
        return f"{chosen[0]}, {chosen[1]}"
    if len(chosen) >= 2 and any(k in chosen[1].lower() for k in ("вул", "улиц", "просп", "бульв", "пров", "пер", "площ")):
        return f"{chosen[0]}, {chosen[1]}"
    return chosen[0] if chosen else (fallback or raw)


async def _reverse_arcgis(http, lat: float, lon: float) -> str:
    params = {
        "location": f"{lon},{lat}",
        "f": "json",
        "langCode": "uk",
    }
    try:
        resp = await http.get(ARCGIS_REVERSE_URL, params=params, timeout=6)
        if resp.status_code != 200:
            return ""
        addr = (resp.json() or {}).get("address") or {}
        candidate = addr.get("Address") or addr.get("ShortLabel") or addr.get("Match_addr") or ""
        return short_place_label(candidate)
    except Exception:
        return ""


async def _reverse_photon(http, lat: float, lon: float) -> str:
    params = {"lat": lat, "lon": lon}
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = await http.get(PHOTON_REVERSE_URL, params=params, headers=headers, timeout=6)
        if resp.status_code != 200:
            return ""
        feats = (resp.json() or {}).get("features") or []
        if not feats:
            return ""
        props = feats[0].get("properties") or {}
        street = str(props.get("street") or "").strip()
        house = str(props.get("housenumber") or "").strip()
        name = str(props.get("name") or "").strip()
        if street and house:
            return f"{street}, {house}"
        if name and street:
            return f"{name}, {street}"
        return street or name or ""
    except Exception:
        return ""


async def _reverse_nominatim(http, lat: float, lon: float) -> str:
    global _last_nominatim_ts, _nominatim_blocked_until, _nominatim_last_block_code
    if time.monotonic() < _nominatim_blocked_until:
        return ""
    params = {
        "lat": lat,
        "lon": lon,
        "format": "json",
        "zoom": 18,
        "accept-language": "uk,ru",
    }
    headers = {"User-Agent": USER_AGENT}
    try:
        async with _nominatim_lock:
            now_locked = time.monotonic()
            if now_locked < _nominatim_blocked_until:
                return ""
            slot_ts = max(now_locked, _last_nominatim_ts + 1.05)
            wait = slot_ts - now_locked
            _last_nominatim_ts = slot_ts
        if wait > 0:
            await asyncio.sleep(wait)
        resp = await http.get(NOMINATIM_REVERSE_URL, params=params, headers=headers, timeout=8)
        if resp.status_code != 200:
            if resp.status_code in {403, 429, 629}:
                _nominatim_blocked_until = time.monotonic() + 300.0
                _nominatim_last_block_code = resp.status_code
            return ""
        data = resp.json() or {}
        addr = data.get("address") or {}
        road = str(addr.get("road") or "").strip()
        house = str(addr.get("house_number") or "").strip()
        if road and house:
            return f"{road}, {house}"
        if road:
            return road
        return short_place_label(data.get("display_name") or "")
    except Exception:
        return ""


async def reverse_geocode(http, lat: float, lon: float) -> str:
    if http is None:
        return ""
    key = (round(lat, 4), round(lon, 4))
    if key in _reverse_cache:
        return _reverse_cache[key]
    for fn in (_reverse_arcgis, _reverse_photon, _reverse_nominatim):
        label = await fn(http, lat, lon)
        if label:
            _reverse_cache[key] = label
            if len(_reverse_cache) > 512:
                _reverse_cache.pop(next(iter(_reverse_cache)))
            return label
    return ""
