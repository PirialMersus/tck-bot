import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager

import httpx

import config

log = logging.getLogger("extract")

KINDS = {"van", "patrol", "checkpoint"}
STATUSES = {"active", "cleared"}

SYSTEM = """Тебе дают одно сообщение из городского чата (город: __CITY__).
Найди в нём указания на места, где замечены мобильные группы оповещения ТЦК, их микроавтобусы
(«бусик», «бус», «газель», «оливки», «тучи», «зелёные» и т.п.), патрули именно ТЦК или блокпосты.

Верни СТРОГО JSON без пояснений и без markdown:
{"events":[{"place":"место как в сообщении","place_normalized":"актуальная улица или ориентир на украинском, __CITY__","kind":"van|patrol|checkpoint","status":"active|cleared","minutes_ago":0}]}

Правила:
- kind="van" — микроавтобус/автомобиль ТЦК; kind="patrol" — только патруль или мобильная группа именно ТЦК; kind="checkpoint" — блокпост.
- Не считай событием обычные патрули полиции, ДПС, Нацполиции, «копов» и любые другие патрули, не относящиеся к ТЦК. Если из сообщения не следует, что патруль принадлежит ТЦК, не добавляй его.
- Если написано старое/советское или русское название улицы (например, Екатерининская -> Європейська, Пушкинская -> Італійська, Жуковского -> Святослава Караванського, Бунина -> Політехнічна, пр-т Гагарина -> пр-т Лесі Українки, Добровольского -> пр-т Володимира Великого, Днепропетровская дорога -> Семена Палія), в place_normalized укажи актуальное современное название на украинском.
- status = "cleared", если пишут, что уехали, чисто, никого нет, снялись.
- minutes_ago: если сказано, сколько минут или часов назад, переведи в минуты; иначе 0.
- Вопросы («где сейчас?»), обсуждения, шутки, реклама, сообщения без конкретного места не включай.
- Если мест несколько, верни несколько событий. Если ничего нет: {"events":[]}.
- Город по умолчанию __CITY__."""

BATCH_SYSTEM = """Тебе дают пронумерованный список сообщений из городского чата (город: __CITY__).
Для каждого сообщения с индексом id найди указания на места, где замечены мобильные группы ТЦК, их микроавтобусы, патрули именно ТЦК или блокпосты, либо сообщения об их уезде (status = "cleared").
Не включай обычные патрули полиции, ДПС, Нацполиции, «копов» или другие патрули, не относящиеся к ТЦК: kind="patrol" допустим только для патруля/мобильной группы ТЦК.
Если в сообщении нет конкретного места (вопрос, флуд, шутка), не включай его в массив results или верни пустой events.
В place_normalized указывай современное актуальное название улицы/ориентира на украинском языке.
Верни СТРОГО JSON формата:
{"results":[{"id":0,"events":[{"place":"...","place_normalized":"...","kind":"van|patrol|checkpoint","status":"active|cleared","minutes_ago":0}]}]}"""

EVENT_ITEM_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "place": {"type": "STRING"},
        "place_normalized": {"type": "STRING"},
        "kind": {
            "type": "STRING",
            "enum": ["van", "patrol", "checkpoint"],
            "description": "van — микроавтобус ТЦК; patrol — только патруль/мобильная группа ТЦК; checkpoint — блокпост",
        },
        "status": {"type": "STRING", "enum": ["active", "cleared"]},
        "minutes_ago": {"type": "INTEGER"},
    },
    "required": ["place", "place_normalized", "kind", "status", "minutes_ago"],
}

EXTRACT_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "events": {"type": "ARRAY", "items": EVENT_ITEM_SCHEMA},
    },
    "required": ["events"],
}

BATCH_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "results": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "INTEGER"},
                    "events": {"type": "ARRAY", "items": EVENT_ITEM_SCHEMA},
                },
                "required": ["id", "events"],
            },
        }
    },
    "required": ["results"],
}

ROUTE_POINTS_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "origin": {"type": "STRING"},
        "destination": {"type": "STRING"},
    },
    "required": ["origin", "destination"],
}

SMALLTALK_MESSAGES = {
    "ок",
    "окей",
    "спс",
    "спасибо",
    "дякую",
    "понял",
    "принял",
    "добре",
    "ладно",
    "привет",
    "привіт",
    "доброе утро",
    "добрый день",
    "добрый вечер",
    "да",
    "нет",
    "ні",
    "так",
    "хз",
    "не знаю",
    "лол",
    "ага",
    "угу",
    "плюс",
}

QUESTION_RE = re.compile(
    r"(?:\bгде\b|\bде\b|\bкто\s+знает|\bхто\s+знає|\bподскажите|\bпідкажіть|\bесть\s+кто|\bє\s+хто|\bкак\s+там|\bяк\s+там|\bшо\s+там|\bчто\s+там|\bчисто\s+ли)",
    flags=re.IGNORECASE,
)

FACT_SIGNAL_RE = re.compile(
    r"(?:\bстоят\b|\bстоит\b|\bстоїть\b|\bстоять\b|\bездит\b|\bїздить\b|\bедет\b|\bїде\b|\bуехали\b|\bпоехали\b|\bснялись\b|\bзнялись\b|\bчисто\b|\bпусто\b|\bбус|\bпатрул|\bблокпост|\bбп\b|\bолив|\bтуч|\bтцк\b|\bпринимают\b|\bостанавливают\b|\bзабрали\b|\bкрест\b|\bперекресток\b|\bперехрестя\b|\bугол\b|\bріг\b|\bвозле\b|\bбіля\b|\bнапротив\b|\bнавпроти\b)",
    flags=re.IGNORECASE,
)

CLEARED_REPLY_RE = re.compile(
    r"\b(?:чисто|уехали|уехал|поехали|поехал|пусто|никого|снялись|знялись|разъехались|роз'?їхались|поїхали|поїхав|вільно|свободно|ушли|проехали|нету|нет\s+никого|нема|немає)\b",
    flags=re.IGNORECASE,
)

TCK_SIGNAL_RE = re.compile(
    r"(?:\bтцк\w*|\bбус\w*|\bгазел\w*|\bоливк\w*|\bтуч\w*|\bзелен\w*|\bзелён\w*|\bвоенкомат\w*|\bвійськкомат\w*|\bповестк\w*)",
    flags=re.IGNORECASE,
)
POLICE_SIGNAL_RE = re.compile(
    r"(?:\bполици\w*|\bполіци\w*|\bполицей\w*|\bполіцей\w*|\bдпс\b|\bкоп(?:ы|и|ов|а)?\b|\bмусор\w*)",
    flags=re.IGNORECASE,
)

CONFIRM_REPLY_RE = re.compile(
    r"(?:^\s*\++\s*$|\b(?:актуально|подтверждаю|підтверджую|еще\s+стоят|ще\s+стоять|на\s+месте|на\s+місці|стоят|стоять|подтвердили|так|да|правда|все\s+еще|досі\s+там)\b)",
    flags=re.IGNORECASE,
)

NEGATION_RE = re.compile(r"\b(?:не\s+чисто|не\s+уехали|не\s+снялись|не\s+пусто|ніби|вроде)\b", flags=re.IGNORECASE)

_client: httpx.AsyncClient | None = None
_gemini_lock = asyncio.Lock()
_last_gemini_ts = 0.0
# Квота у Gemini считается отдельно на модель, поэтому cooldown тоже ведём
# отдельно на модель: 429 на одной модели не должен блокировать остальные.
_gemini_cooldown_until: dict[str, float] = {}

# Статистика вызовов Gemini по назначениям (видна в /status): "calls" —
# фактические HTTP-попытки к API с запуска процесса, "cache_hits" —
# сколько normalize/route_points обслужил текстовый кэш вместо API.
GEMINI_STATS: dict[str, dict[str, int]] = {
    "calls": {"extract": 0, "extract_batch": 0, "normalize_place": 0, "extract_route_points": 0},
    "cache_hits": {"normalize_place": 0, "extract_route_points": 0},
}

# Память-кэш успешных текстовых ответов; второй уровень — SQLite
# (gemini_text_cache в storage), туда пишем только если storage передан.
_normalize_cache: OrderedDict[str, tuple[str, float]] = OrderedDict()
_route_points_cache: OrderedDict[str, tuple[str, float]] = OrderedDict()


def gemini_text_cache_sizes() -> dict[str, int]:
    return {"normalize_place": len(_normalize_cache), "extract_route_points": len(_route_points_cache)}


def _gemini_text_cache_params() -> tuple[float, int]:
    ttl = float(getattr(config, "GEMINI_TEXT_CACHE_TTL_HOURS", 168) or 168) * 3600
    max_size = int(getattr(config, "GEMINI_TEXT_CACHE_MAX_SIZE", 2000) or 2000)
    return ttl, max_size


def _text_cache_key(purpose: str, text: str) -> str:
    prefix = "normalize:" if purpose == "normalize_place" else "route:"
    return prefix + " ".join((text or "").strip().lower().split())


def _mem_text_cache_get(cache: OrderedDict, key: str) -> str | None:
    entry = cache.get(key)
    if entry is None:
        return None
    value, expires_at = entry
    if expires_at < time.time():
        cache.pop(key, None)
        return None
    cache.move_to_end(key)
    return value


def _mem_text_cache_set(cache: OrderedDict, key: str, value: str) -> None:
    ttl, max_size = _gemini_text_cache_params()
    cache[key] = (value, time.time() + ttl)
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


async def _gemini_text_cache_get(purpose: str, key: str, cache: OrderedDict, storage=None) -> str | None:
    value = _mem_text_cache_get(cache, key)
    if value is not None:
        GEMINI_STATS["cache_hits"][purpose] = GEMINI_STATS["cache_hits"].get(purpose, 0) + 1
        return value
    getter = getattr(storage, "get_gemini_text_cache", None) if storage is not None else None
    if getter is not None:
        try:
            value = await getter(key)
        except Exception as exc:
            log.warning("gemini text cache get failed: %s", type(exc).__name__)
            return None
        if value is not None:
            _mem_text_cache_set(cache, key, value)
            GEMINI_STATS["cache_hits"][purpose] = GEMINI_STATS["cache_hits"].get(purpose, 0) + 1
            return value
    return None


async def _gemini_text_cache_set(purpose: str, key: str, value: str, cache: OrderedDict, storage=None) -> None:
    _mem_text_cache_set(cache, key, value)
    setter = getattr(storage, "set_gemini_text_cache", None) if storage is not None else None
    if setter is not None:
        ttl, max_size = _gemini_text_cache_params()
        try:
            await setter(key, value, ttl, max_size)
        except Exception as exc:
            log.warning("gemini text cache set failed: %s", type(exc).__name__)


def _decode_route_points_cache(cached: str) -> tuple[str, str] | None:
    try:
        points = json.loads(cached)
    except (TypeError, ValueError):
        return None
    if isinstance(points, list) and len(points) == 2 and all(points):
        return str(points[0]), str(points[1])
    return None


# Singleflight по ключу кэша: одновременные одинаковые запросы не идут
# пачкой в Gemini — первый выполняет запрос и кладёт результат, остальные
# ждут на этом же ключе и забирают готовое из кэша при повторной проверке.
_singleflight_locks: dict[str, asyncio.Lock] = {}
_singleflight_users: dict[str, int] = {}


@asynccontextmanager
async def _key_lock(key: str):
    lock = _singleflight_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _singleflight_locks[key] = lock
    _singleflight_users[key] = _singleflight_users.get(key, 0) + 1
    try:
        await lock.acquire()
    except BaseException:
        _singleflight_users[key] -= 1
        if _singleflight_users[key] <= 0:
            _singleflight_users.pop(key, None)
            if _singleflight_locks.get(key) is lock:
                _singleflight_locks.pop(key, None)
        raise
    try:
        yield
    finally:
        lock.release()
        _singleflight_users[key] -= 1
        if _singleflight_users[key] <= 0:
            _singleflight_users.pop(key, None)
            if _singleflight_locks.get(key) is lock:
                _singleflight_locks.pop(key, None)


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=20.0)
    return _client


async def close_client():
    global _client
    if _client is not None:
        client = _client
        _client = None
        await client.aclose()


def should_analyze_message(text: str) -> bool:
    clean_text = " ".join((text or "").split())
    if len(clean_text) < 4:
        return False
    low = clean_text.lower().strip(".,!?:;()[]{}\"'` ")
    if low in SMALLTALK_MESSAGES:
        return False
    without_urls = re.sub(r"https?://\S+|t\.me/\S+|@\w+", "", clean_text).strip()
    if len(without_urls) < 4:
        return False
    if clean_text.endswith("?") and len(clean_text) < 120:
        clauses = [c.strip() for c in re.split(r"[.!?\n]+", clean_text[:-1]) if c.strip()]
        has_assertion = len(clauses) > 1 and any(FACT_SIGNAL_RE.search(c) and not QUESTION_RE.search(c) for c in clauses)
        if not has_assertion:
            return False
    if QUESTION_RE.search(clean_text) and len(clean_text) < 120 and not FACT_SIGNAL_RE.search(clean_text):
        return False
    return True


def classify_reply_action(text: str) -> str | None:
    clean_text = " ".join((text or "").split())
    if not clean_text or len(clean_text) > 90:
        return None
    if "?" in clean_text or NEGATION_RE.search(clean_text):
        return None
    if CLEARED_REPLY_RE.search(clean_text):
        return "cleared"
    if CONFIRM_REPLY_RE.search(clean_text):
        return "confirm"
    return None


def _loads(raw: str) -> dict:
    a, b = raw.find("{"), raw.rfind("}")
    if a < 0 or b <= a:
        return {}
    try:
        return json.loads(raw[a : b + 1])
    except json.JSONDecodeError:
        return {}


def clean(data: dict) -> list[dict]:
    out = []
    for it in (data or {}).get("events") or []:
        if not isinstance(it, dict):
            continue
        place = str(it.get("place") or "").strip()
        norm = str(it.get("place_normalized") or place).strip()
        kind = it.get("kind") if it.get("kind") in KINDS else "van"
        status = it.get("status") if it.get("status") in STATUSES else "active"
        try:
            ago = max(0, min(int(it.get("minutes_ago") or 0), 24 * 60))
        except (TypeError, ValueError):
            ago = 0
        if not (place or norm):
            continue
        out.append(
            {
                "place": place or norm,
                "place_normalized": norm or place,
                "kind": kind,
                "status": status,
                "minutes_ago": ago,
            }
        )
    return out


def _drop_non_tck_police_events(items: list[dict], text: str) -> list[dict]:
    """Страховка от того, что модель всё же вернёт полицейский патруль.

    Если в сообщении речь только о полиции/ДПС и нет признаков ТЦК,
    оставляем разве что блокпост. Иначе обычный патруль стал бы
    отметкой «Патруль (ТЦК)» и попал бы на карту и в объезд.
    """
    if not items:
        return items
    low = text or ""
    if not POLICE_SIGNAL_RE.search(low) or TCK_SIGNAL_RE.search(low):
        return items
    return [item for item in items if item.get("kind") == "checkpoint"]


def _strip_chat_noise(text: str) -> str:
    s = re.sub(r"[\u200b-\u200d\ufeff]", "", text or "")
    s = re.split(r"(?:Для связи:|Вступить\s+@|https?://t\.me/|t\.me/)", s, maxsplit=1, flags=re.IGNORECASE)[0]
    return " ".join(s.split()).strip()


def _fallback_extract_local(text: str) -> list[dict]:
    if not should_analyze_message(text):
        return []
    raw_lines = [re.sub(r"[\u200b-\u200d\ufeff]", "", ln).strip() for ln in (text or "").splitlines() if ln.strip()]
    house_place = ""
    for ln in raw_lines:
        if ln.startswith("🏠"):
            house_place = ln.lstrip("🏠").strip()
            house_place = re.sub(r"#", "", house_place)
            house_place = re.sub(r"\b\d{5}\b", "", house_place)
            house_place = re.sub(r"\([^)]*\)", "", house_place)
            house_place = " ".join(house_place.replace(" ,", ",").split()).strip(" ,.")
            break

    clean_text = _strip_chat_noise(text)
    if not clean_text:
        return []
    low = clean_text.lower()

    has_checkpoint = bool(re.search(r"(?:блокпост|\bбп\b)", low))
    has_tck_signal = bool(TCK_SIGNAL_RE.search(low))
    is_cleared = bool(CLEARED_REPLY_RE.search(low)) and not NEGATION_RE.search(low)
    has_threat = has_checkpoint or has_tck_signal
    if not has_threat and not is_cleared:
        return []
    # «Полиция патрулирует» и прочие обычные патрули — не отметка.
    # Явное «чисто/уехали» без признаков ТЦК оставляем для снятия старой
    # отметки, но сообщения именно про полицию не должны ничего удалять.
    if not has_threat and POLICE_SIGNAL_RE.search(low):
        return []

    if has_checkpoint:
        kind = "checkpoint"
    elif re.search(r"(?:патрул|пеш)", low):
        kind = "patrol"
    else:
        kind = "van"
    status = "cleared" if is_cleared else "active"

    place = house_place
    if not place:
        tags = [
            t.strip(".,!?:;()[]{}\"' ")
            for t in re.findall(r"#+([А-ЯЁІЇЄҐа-яёіїєґA-Za-z0-9_.-]+)", clean_text)
        ]
        tags = [
            t.replace("_", " ")
            for t in tags
            if t.lower() not in {"блокпост", "бп", "тцк", "бус", "бусик", "патруль", "черёмушки", "черемушки", "таирова", "поскот", "центр"}
        ]
        if tags:
            place = " ".join(tags[:2])

    if not place:
        split_parts = re.split(
            r"(?:блокпост|\bбп\b|только\s+что|заехали|стоят|стоит|стоїть|очень\s+много|мусора|тцк|бус|проверка|планшет)",
            clean_text,
            maxsplit=1,
            flags=re.IGNORECASE,
        )
        head = split_parts[0].strip()
        if len(head) < 3 and len(split_parts) > 1:
            head = re.sub(r"\b\d+\s*(?:мин|минут|минуты|час|часа|часов|хв)\w*\s*(?:назад)?", "", split_parts[1], flags=re.IGNORECASE)
        head = re.sub(r"#", "", head)
        head = re.sub(r"^(?:на|в|возле|біля|у|по)\s+", "", head.strip(), flags=re.IGNORECASE)
        head = re.sub(r"[^\w\s.,'-]", " ", head)
        head = " ".join(head.split()).strip(" ,.-")
        if len(head) >= 3:
            place = head[:80]

    if not place or len(place) < 3:
        return []

    norm = f"{place}, {config.CITY_NAME}" if config.CITY_NAME.lower() not in place.lower() else place
    return [{"place": place, "place_normalized": norm, "kind": kind, "status": status, "minutes_ago": 0}]


async def _post_gemini(payload: dict, http: httpx.AsyncClient | None = None, purpose: str = "extract") -> str | None:
    global _last_gemini_ts
    client = http if http is not None else _get_client()
    models = [config.GEMINI_MODEL]
    # Старые имена (gemini-2.0-flash*, gemini-2.5-flash-lite) Google уже вывел
    # из эксплуатации (404 "no longer available"). Идём от маленьких моделей
    # к большим: у flash-lite квоты на free tier больше, а для разбора чата
    # их качества хватает; большая 3.8-flash — только последний резерв.
    # Квота считается отдельно на модель, поэтому каждая модель в списке —
    # ещё один дневной лимит в запасе.
    for candidate_model in (
        config.GEMINI_FALLBACK_MODEL,
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-3.8-flash",
    ):
        if candidate_model and candidate_model not in models:
            models.append(candidate_model)

    headers = {"x-goog-api-key": config.GEMINI_API_KEY} if config.GEMINI_API_KEY else {}
    last_exc: Exception | None = None

    for model_name in models:
        if time.monotonic() < _gemini_cooldown_until.get(model_name, 0.0):
            continue
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        for attempt in range(2):
            try:
                async with _gemini_lock:
                    now_mono = time.monotonic()
                    slot_ts = max(now_mono, _last_gemini_ts + 3.5)
                    wait = slot_ts - now_mono
                    _last_gemini_ts = slot_ts
                if wait > 0:
                    await asyncio.sleep(wait)
                # 3.x-модели нередко думают дольше 25 c — общий timeout клиента
                # из main.py для них тесноват, расширяем на запрос.
                GEMINI_STATS["calls"][purpose] = GEMINI_STATS["calls"].get(purpose, 0) + 1
                resp = await client.post(url, headers=headers, json=payload, timeout=60.0)
                status = getattr(resp, "status_code", 200)
                if status == 404:
                    break
                if status == 429:
                    # Квота кончилась именно на этой модели — не ретраим её же,
                    # а сразу пробуем следующую модель со своей квотой.
                    _gemini_cooldown_until[model_name] = time.monotonic() + 120.0
                    break
                if status in {500, 502, 503, 504}:
                    if attempt < 1:
                        await asyncio.sleep(1.5)
                        continue
                    break
                resp.raise_for_status()
                data = resp.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                return "".join(p.get("text", "") for p in parts)
            except Exception as exc:
                last_exc = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status == 404:
                    break
                if status == 429:
                    _gemini_cooldown_until[model_name] = time.monotonic() + 120.0
                    break
                if status in {500, 502, 503, 504} and attempt < 1:
                    await asyncio.sleep(1.5)
                    continue
                raise
    if last_exc is not None:
        raise last_exc
    return None


async def extract(text: str, http: httpx.AsyncClient | None = None) -> list[dict]:
    if not should_analyze_message(text):
        return []
    system = SYSTEM.replace("__CITY__", config.CITY_NAME)
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": text[:2500]}]}],
        "generationConfig": {
            "maxOutputTokens": 600,
            "responseMimeType": "application/json",
            "responseSchema": EXTRACT_RESPONSE_SCHEMA,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    try:
        raw = await _post_gemini(payload, http=http, purpose="extract")
        if raw:
            parsed = clean(_loads(raw))
            parsed = _drop_non_tck_police_events(parsed, text)
            if parsed:
                return parsed
    except Exception as exc:
        log.warning("extract failed: %s", type(exc).__name__)
    return _fallback_extract_local(text)


async def extract_batch(items: list[tuple[int, str]], http: httpx.AsyncClient | None = None) -> dict[int, list[dict]]:
    if not items:
        return {}
    system = BATCH_SYSTEM.replace("__CITY__", config.CITY_NAME)
    formatted_lines = [f"[{idx}] {text[:1200]}" for idx, text in items]
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": "\n---\n".join(formatted_lines)}]}],
        "generationConfig": {
            "maxOutputTokens": 1800,
            "responseMimeType": "application/json",
            "responseSchema": BATCH_RESPONSE_SCHEMA,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    try:
        raw = await _post_gemini(payload, http=http, purpose="extract_batch")
        if not raw:
            return {}
        parsed = _loads(raw)
        out: dict[int, list[dict]] = {}
        texts_by_id = {int(idx): text for idx, text in items}
        results = parsed.get("results")
        if not isinstance(results, list):
            return {}
        for entry in results:
            if not isinstance(entry, dict):
                continue
            try:
                entry_id = int(entry.get("id"))
            except (TypeError, ValueError):
                continue
            if entry_id not in texts_by_id or not isinstance(entry.get("events"), list):
                continue
            cleaned = clean({"events": entry["events"]})
            out[entry_id] = _drop_non_tck_police_events(cleaned, texts_by_id.get(entry_id, ""))
        # BATCH_SYSTEM permits omitting messages without events. A valid empty
        # result must not trigger a separate Gemini call for every input.
        if results and not out:
            return {}
        return {idx: out.get(idx, []) for idx in texts_by_id}
    except Exception as exc:
        log.warning("extract_batch failed: %s", type(exc).__name__)
        return {}


async def normalize_place(place: str, http: httpx.AsyncClient | None = None, storage=None) -> str:
    # Успешный результат кэшируем (память + SQLite, если storage передан):
    # одна и та же разговорная улица у следующего пользователя в Gemini
    # уже не уходит. Пустой результат (429/сбой) не кэшируем.
    key = _text_cache_key("normalize_place", place)
    cached = await _gemini_text_cache_get("normalize_place", key, _normalize_cache, storage)
    if cached is not None:
        return cached
    async with _key_lock(key):
        cached = await _gemini_text_cache_get("normalize_place", key, _normalize_cache, storage)
        if cached is not None:
            return cached
        prompt = (
            f"Преобразуй разговорное или устаревшее название места в городе {config.CITY_NAME} в точный современный адрес "
            f"или название улицы/площади на украинском языке для геокодера. Верни только короткую строку без кавычек и пояснений: {place}"
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 256, "thinkingConfig": {"thinkingBudget": 0}},
        }
        try:
            raw = await _post_gemini(payload, http=http, purpose="normalize_place")
            result = (raw or "").strip()
        except Exception as exc:
            log.warning("normalize_place failed: %s", type(exc).__name__)
            return ""
        if result:
            await _gemini_text_cache_set("normalize_place", key, result, _normalize_cache, storage)
        return result


async def extract_route_points(text: str, http: httpx.AsyncClient | None = None, storage=None) -> tuple[str, str] | None:
    # Аналогично normalize_place: успешный разбор фразы кэшируем,
    # неуспешный (None) — нет, чтобы временный сбой не зацементировался.
    key = _text_cache_key("extract_route_points", text)
    cached = await _gemini_text_cache_get("extract_route_points", key, _route_points_cache, storage)
    if cached is not None:
        decoded = _decode_route_points_cache(cached)
        if decoded is not None:
            return decoded
    async with _key_lock(key):
        cached = await _gemini_text_cache_get("extract_route_points", key, _route_points_cache, storage)
        if cached is not None:
            decoded = _decode_route_points_cache(cached)
            if decoded is not None:
                return decoded
        prompt = (
            f"Извлеки из запроса пользователя по городу {config.CITY_NAME} точку отправления (origin) и точку назначения (destination). "
            'Верни СТРОГО JSON без markdown: {"origin":"...","destination":"..."}. '
            "Если в тексте указана только одна точка назначения или это не маршрут, верни пустые строки."
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": f"{prompt}\n\nЗапрос: {text[:400]}"}]}],
            "generationConfig": {
                "maxOutputTokens": 256,
                "responseMimeType": "application/json",
                "responseSchema": ROUTE_POINTS_SCHEMA,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        try:
            raw = await _post_gemini(payload, http=http, purpose="extract_route_points")
            if not raw:
                return None
            parsed = _loads(raw)
            origin = str(parsed.get("origin") or "").strip()
            dest = str(parsed.get("destination") or "").strip()
            if origin and dest:
                await _gemini_text_cache_set(
                    "extract_route_points",
                    key,
                    json.dumps([origin, dest], ensure_ascii=False),
                    _route_points_cache,
                    storage,
                )
                return origin, dest
        except Exception:
            return None
        return None
