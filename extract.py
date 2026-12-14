"""Разбор сообщений чата в структуру через Claude API."""
import json
import logging

import httpx

import config

log = logging.getLogger("extract")

KINDS = {"van", "patrol", "checkpoint"}
STATUSES = {"active", "cleared"}

SYSTEM = """Тебе дают одно сообщение из городского чата (город: __CITY__).
Найди в нём указания на места, где замечены мобильные группы оповещения ТЦК, их микроавтобусы
(«бусик», «бус», «газель» и т.п.), патрули или блокпосты.

Верни СТРОГО JSON без пояснений и без markdown:
{"events":[{"place":"место как в сообщении","place_normalized":"улица или ориентир, город (по возможности на украинском)","kind":"van|patrol|checkpoint","status":"active|cleared","minutes_ago":0}]}

Правила:
- status = "cleared", если пишут, что уехали, чисто, никого нет.
- minutes_ago: если сказано, сколько минут или часов назад, переведи в минуты; иначе 0.
- Вопросы («где сейчас?»), обсуждения, шутки, реклама, сообщения без конкретного места не включай.
- Если мест несколько, верни несколько событий. Если ничего нет: {"events":[]}.
- Город по умолчанию __CITY__."""

_client = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=20.0)
    return _client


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
            {"place": place or norm, "place_normalized": norm or place, "kind": kind, "status": status, "minutes_ago": ago}
        )
    return out


async def extract(text: str) -> list[dict]:
    system = SYSTEM.replace("__CITY__", config.CITY_NAME)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent"
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": text[:700]}]}],
        "generationConfig": {
            "maxOutputTokens": 400,
            "responseMimeType": "application/json",
        },
    }
    try:
        resp = await _get_client().post(url, params={"key": config.GEMINI_API_KEY}, json=payload)
        resp.raise_for_status()
        data = resp.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = "".join(p.get("text", "") for p in parts)
    except Exception as exc:
        log.warning("extract failed: %s", type(exc).__name__)
        return []
    return clean(_loads(raw))


async def normalize_place(place: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent"
    prompt = (
        f"Преобразуй разговорное название места в городе {config.CITY_NAME} в точный адрес или название "
        f"улицы/площади на украинском языке для геокодера. Верни только короткую строку без кавычек и пояснений: {place}"
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 256, "thinkingConfig": {"thinkingBudget": 0}},
    }
    try:
        resp = await _get_client().post(url, params={"key": config.GEMINI_API_KEY}, json=payload)
        resp.raise_for_status()
        data = resp.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip()
    except Exception as exc:
        log.warning("normalize_place failed: %s", type(exc).__name__)
        return ""


async def extract_route_points(text: str) -> tuple[str, str] | None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent"
    prompt = (
        f"Извлеки из запроса пользователя по городу {config.CITY_NAME} точку отправления (origin) и точку назначения (destination). "
        'Верни СТРОГО JSON без markdown: {"origin":"...","destination":"..."}. '
        "Если в тексте указана только одна точка назначения или это не маршрут, верни пустые строки."
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": f"{prompt}\n\nЗапрос: {text[:300]}"}]}],
        "generationConfig": {
            "maxOutputTokens": 256,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    try:
        resp = await _get_client().post(url, params={"key": config.GEMINI_API_KEY}, json=payload)
        resp.raise_for_status()
        data = resp.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = "".join(p.get("text", "") for p in parts)
        parsed = _loads(raw)
        origin = str(parsed.get("origin") or "").strip()
        dest = str(parsed.get("destination") or "").strip()
        if origin and dest:
            return origin, dest
    except Exception:
        return None
    return None
