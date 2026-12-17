import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl, urlencode


def sign_map_token(user_id: int, bot_token: str, ttl_seconds: int = 86400, now: float | None = None) -> str:
    if not bot_token:
        return ""
    now_ts = int(now if now is not None else time.time())
    exp = now_ts + ttl_seconds
    payload = f"{user_id}.{exp}"
    sig = hmac.new(bot_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{payload}.{sig}"


def verify_map_token(token: str, bot_token: str, now: float | None = None) -> int | None:
    if not token or not bot_token:
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    uid_raw, exp_raw, sig = parts
    try:
        user_id = int(uid_raw)
        exp = int(exp_raw)
    except ValueError:
        return None
    now_ts = int(now if now is not None else time.time())
    if exp < now_ts:
        return None
    payload = f"{user_id}.{exp}"
    expected_sig = hmac.new(bot_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(sig, expected_sig):
        return None
    return user_id


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_seconds: int = 86400,
    now: float | None = None,
) -> int | None:
    if not init_data or not bot_token:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        return None
    auth_date_raw = pairs.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except ValueError:
        return None
    now_ts = int(now if now is not None else time.time())
    if now_ts - auth_date > max_age_seconds or auth_date > now_ts + 300:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(received_hash, expected_hash):
        return None

    user_raw = pairs.get("user")
    if not user_raw:
        return None
    try:
        user_obj = json.loads(user_raw)
        return int(user_obj["id"])
    except (ValueError, KeyError, TypeError):
        return None


def append_map_token(
    base_url: str,
    user_id: int | None,
    bot_token: str,
    params: dict | None = None,
) -> str:
    clean = base_url.rstrip("/")
    if not user_id or not bot_token:
        return f"{clean}/map"
    token = sign_map_token(user_id, bot_token)
    query_values = {"token": token}
    if params:
        query_values.update({str(k): str(v) for k, v in params.items() if v is not None})
    query = urlencode(query_values)
    return f"{clean}/map?{query}"
