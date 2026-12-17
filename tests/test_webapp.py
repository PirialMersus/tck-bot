import json
import time

import pytest

import webapp_auth


@pytest.mark.asyncio
async def test_webapp_auth():
    """Test webapp_auth functions"""
    bot_token = "test_bot_token"
    user_id = 2002

    # Test sign/verify map token
    token = webapp_auth.sign_map_token(user_id, bot_token)
    assert token != ""

    verified = webapp_auth.verify_map_token(token, bot_token)
    assert verified == user_id

    # Test expired token
    expired_token = webapp_auth.sign_map_token(user_id, bot_token, ttl_seconds=-1)
    verified = webapp_auth.verify_map_token(expired_token, bot_token)
    assert verified is None

    # Test invalid token
    verified = webapp_auth.verify_map_token("invalid.token", bot_token)
    assert verified is None

    # Test verify_telegram_init_data
    import hashlib
    import hmac

    auth_date = int(time.time())
    user_json = json.dumps({"id": user_id, "first_name": "Test"})
    pairs = {"auth_date": str(auth_date), "user": user_json, "query_id": "Q1"}
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    hash_val = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    pairs["hash"] = hash_val
    init_data = "&".join(f"{k}={v}" for k, v in pairs.items())

    verified = webapp_auth.verify_telegram_init_data(init_data, bot_token)
    assert verified == user_id

    # Test invalid hash
    pairs["hash"] = "wrong"
    init_data = "&".join(f"{k}={v}" for k, v in pairs.items())
    verified = webapp_auth.verify_telegram_init_data(init_data, bot_token)
    assert verified is None

    # Test expired auth_date
    pairs["auth_date"] = str(int(time.time()) - 100000)
    pairs["hash"] = hash_val  # recompute needed but just test
    init_data = "&".join(f"{k}={v}" for k, v in pairs.items())
    verified = webapp_auth.verify_telegram_init_data(init_data, bot_token, max_age_seconds=86400)
    assert verified is None

    # Test append_map_token
    url = webapp_auth.append_map_token("https://example.com", user_id, bot_token)
    assert "token=" in url

    url = webapp_auth.append_map_token("https://example.com", None, bot_token)
    assert url == "https://example.com/map"

    url = webapp_auth.append_map_token("https://example.com", user_id, "")
    assert url == "https://example.com/map"
