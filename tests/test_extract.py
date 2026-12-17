import asyncio
import json
from collections import OrderedDict
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import config
import extract
from storage import SQLiteStorage


@pytest.mark.asyncio
async def test_extract_cache_operations():
    """Test Gemini text cache get/set operations"""
    cache = OrderedDict()
    storage = SQLiteStorage(":memory:")
    await storage.init()

    # Test _gemini_text_cache_get from memory
    key = "test_key"
    value = "test_value"
    await extract._gemini_text_cache_set("test_purpose", key, value, cache, storage)

    result = await extract._gemini_text_cache_get("test_purpose", key, cache, storage)
    assert result == value

    # Test cache miss
    result = await extract._gemini_text_cache_get("test_purpose", "nonexistent", cache, storage)
    assert result is None

    # Test from storage fallback
    await storage.set_gemini_text_cache(key, "storage_value", 3600, 100)
    cache.clear()
    result = await extract._gemini_text_cache_get("test_purpose", key, cache, storage)
    assert result == "storage_value"
    await storage.close()

    # Test _decode_route_points_cache
    cached = json.dumps(["origin", "destination"])
    result = extract._decode_route_points_cache(cached)
    assert result == ("origin", "destination")

    # Test invalid cache
    result = extract._decode_route_points_cache("invalid")
    assert result is None

    result = extract._decode_route_points_cache(json.dumps(["only_one"]))
    assert result is None


@pytest.mark.asyncio
async def test_extract_classification():
    """Test message classification functions"""
    # Test should_analyze_message
    assert extract.should_analyze_message("Сегедская бусик стоит") is True
    assert extract.should_analyze_message("привет") is False
    assert extract.should_analyze_message("где автобус?") is False
    assert extract.should_analyze_message("") is False
    assert extract.should_analyze_message("   ") is False

    # Test classify_reply_action
    assert extract.classify_reply_action("уехали") == "cleared"
    assert extract.classify_reply_action("чисто") == "cleared"
    assert extract.classify_reply_action("подтверждаю") == "confirm"
    assert extract.classify_reply_action("да") == "confirm"
    assert extract.classify_reply_action("нет") is None  # negation
    assert extract.classify_reply_action("где?") is None  # question
    assert extract.classify_reply_action("") is None
    assert extract.classify_reply_action("x" * 100) is None  # too long


@pytest.mark.asyncio
async def test_extract_fallback_local():
    """Test _fallback_extract_local"""
    # Should return empty for non-analyzable messages
    result = extract._fallback_extract_local("привет")
    assert result == []

    # Test with patterns
    result = extract._fallback_extract_local("бусик на Сегедской")
    # May or may not find, but should not crash


@pytest.mark.asyncio
async def test_extract_batch_processing():
    """Test extract_batch function with various inputs"""
    http = httpx.AsyncClient(timeout=5.0)

    raw = json.dumps({"results": [{"id": i, "events": []} for i in range(2)]})
    async with http:
        with patch.object(extract, "_post_gemini", AsyncMock(return_value=raw)):
            assert await extract.extract_batch([(0, "A"), (1, "B")], http=http) == {0: [], 1: []}


@pytest.mark.asyncio
async def test_cache_failure_and_cancelled_waiter():
    db = AsyncMock()
    db.get_gemini_text_cache.side_effect = OSError()
    db.set_gemini_text_cache.side_effect = OSError()
    cache = OrderedDict()
    assert await extract._gemini_text_cache_get("test", "k", cache, db) is None
    await extract._gemini_text_cache_set("test", "k", "value", cache, db)
    assert extract._mem_text_cache_get(cache, "k") == "value"

    async def waiter():
        async with extract._key_lock("k"):
            pytest.fail("cancelled task acquired lock")

    async with extract._key_lock("k"):
        task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "k" not in extract._singleflight_users and "k" not in extract._singleflight_locks


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 429, 503])
async def test_gemini_retry(monkeypatch, status):
    monkeypatch.setattr(extract, "_gemini_cooldown_until", {})
    monkeypatch.setattr(extract, "_last_gemini_ts", 0)
    monkeypatch.setattr(extract.asyncio, "sleep", AsyncMock())
    http = AsyncMock()
    req = httpx.Request("POST", "https://example.org")
    success = httpx.Response(
        200, request=req, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
    )
    http.post.side_effect = [httpx.Response(status, request=req), success]
    assert await extract._post_gemini({}, http) == "ok"
    assert http.post.await_count == 2
    if status == 429:
        assert config.GEMINI_MODEL in extract._gemini_cooldown_until


@pytest.mark.asyncio
async def test_malformed_batch(monkeypatch):
    post = AsyncMock(side_effect=[None, '{"results":[null,{"id":"bad"}]}', OSError()])
    monkeypatch.setattr(extract, "_post_gemini", post)
    assert await extract.extract_batch([]) == {}
    for _ in range(3):
        assert await extract.extract_batch([(1, "test")]) == {}
    assert post.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("results", [[], [{"id": 1, "events": []}]])
async def test_batch_omitted_messages_are_already_processed(monkeypatch, results):
    post = AsyncMock(return_value=json.dumps({"results": results}))
    monkeypatch.setattr(extract, "_post_gemini", post)
    assert await extract.extract_batch([(1, "A"), (3, "B")]) == {1: [], 3: []}
    post.assert_awaited_once()
