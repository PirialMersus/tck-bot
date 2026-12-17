import os

from dotenv import load_dotenv

load_dotenv()


def _ints(value: str) -> list[int]:
    return [int(x) for x in value.replace(" ", "").split(",") if x]


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


TG_API_ID = int(os.getenv("TG_API_ID") or 0)
TG_API_HASH = os.getenv("TG_API_HASH", "")
TG_SESSION = os.getenv("TG_SESSION", "")
GROUPS = _ints(os.getenv("GROUPS", ""))

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID") or 0)
RESTRICT_TO_ALLOWED_USER = _bool("RESTRICT_TO_ALLOWED_USER", False)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# ВНИМАНИЕ: значения из env (Render/.env) перекрывают эти дефолты. После
# исчерпания дневной квоты одной модели бот сам уходит на fallback-имена из
# extract._post_gemini, но основную модель в env тоже стоит держать живой.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
ORS_API_KEY = os.getenv("ORS_API_KEY", "")
OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "https://router.project-osrm.org/route/v1/driving").rstrip("/")

CITY_NAME = os.getenv("CITY_NAME", "Одеса")
CITY_LAT = float(os.getenv("CITY_LAT") or 46.4825)
CITY_LON = float(os.getenv("CITY_LON") or 30.7233)
CITY_RADIUS_KM = float(os.getenv("CITY_RADIUS_KM") or 40)

TTL_MINUTES = int(os.getenv("TTL_MINUTES") or 30)
CHECKPOINT_TTL_MINUTES = int(os.getenv("CHECKPOINT_TTL_MINUTES") or 60)
AVOID_RADIUS_M = int(os.getenv("AVOID_RADIUS_M") or 350)
# Живые сообщения чата не шлём в Gemini по одному: копим буфер и разбираем
# батчем раз в GROUP_FLUSH_SECONDS или по достижении GROUP_FLUSH_BATCH_SIZE.
# Лимит квоты считается в запросах, поэтому батч из 15 сообщений вместо
# 15 одиночных запросов экономит дневной лимит примерно в 15 раз.
GROUP_FLUSH_SECONDS = int(os.getenv("GROUP_FLUSH_SECONDS") or 120)
# Сколько последних сообщений брать в warmup после (ре)старта. Деплой на
# бесплатном Render стирает локальную БД, поэтому warmup — единственный
# способ восстановить отметки. 80 сообщений в активном чате покрывают
# лишь последние минуты, а окно восстановления — весь TTL (60 мин).
WARMUP_LIMIT_PER_GROUP = int(os.getenv("WARMUP_LIMIT_PER_GROUP") or 400)
GROUP_FLUSH_BATCH_SIZE = int(os.getenv("GROUP_FLUSH_BATCH_SIZE") or 15)
WEBAPP_URL = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
REQUIRE_WEBAPP_AUTH = _bool("REQUIRE_WEBAPP_AUTH", bool(BOT_TOKEN))

DB_PATH = os.getenv("DB_PATH", "data/bot_state.db")
GEOCODE_CACHE_MAX_SIZE = int(os.getenv("GEOCODE_CACHE_MAX_SIZE") or 2000)
GEOCODE_CACHE_TTL_HOURS = int(os.getenv("GEOCODE_CACHE_TTL_HOURS") or 168)
# Кэш текстовых ответов Gemini (normalize_place / extract_route_points):
# одна и та же разговорная улица у многих пользователей не должна каждый
# раз заново уходить в Gemini. Неуспешные ответы не кэшируем.
GEMINI_TEXT_CACHE_MAX_SIZE = int(os.getenv("GEMINI_TEXT_CACHE_MAX_SIZE") or 2000)
GEMINI_TEXT_CACHE_TTL_HOURS = int(os.getenv("GEMINI_TEXT_CACHE_TTL_HOURS") or 168)
