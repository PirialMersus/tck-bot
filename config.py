import os

from dotenv import load_dotenv

load_dotenv()


def _ints(value: str) -> list[int]:
    return [int(x) for x in value.replace(" ", "").split(",") if x]


TG_API_ID = int(os.getenv("TG_API_ID") or 0)
TG_API_HASH = os.getenv("TG_API_HASH", "")
TG_SESSION = os.getenv("TG_SESSION", "")
GROUPS = _ints(os.getenv("GROUPS", ""))

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID") or 0)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
ORS_API_KEY = os.getenv("ORS_API_KEY", "")

CITY_NAME = os.getenv("CITY_NAME", "Одеса")
CITY_LAT = float(os.getenv("CITY_LAT") or 46.4825)
CITY_LON = float(os.getenv("CITY_LON") or 30.7233)
CITY_RADIUS_KM = float(os.getenv("CITY_RADIUS_KM") or 40)

TTL_MINUTES = int(os.getenv("TTL_MINUTES") or 60)
AVOID_RADIUS_M = int(os.getenv("AVOID_RADIUS_M") or 350)
WEBAPP_URL = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
