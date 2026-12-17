import time

import pytest

from storage import SQLiteStorage
from store import Event


@pytest.mark.asyncio
async def test_storage_operations():
    """Test SQLiteStorage operations"""
    storage = SQLiteStorage(":memory:")
    await storage.init()

    # Test save/load events
    events = [
        Event(time.time(), 46.5, 30.7, "Test", "van", 2),
        Event(time.time(), 46.6, 30.8, "Test2", "patrol"),
    ]
    await storage.save_events(events)
    loaded = await storage.load_events(0)
    assert len(loaded) == 2

    # Test user operations
    await storage.upsert_user(2002, "Test User")
    await storage.set_user_origin(2002, 46.5, 30.7)
    await storage.set_user_saved_place(2002, "home", 46.5, 30.7, "Home")
    await storage.set_user_saved_place(2002, "work", 46.6, 30.8, "Work")
    await storage.set_user_preferences(2002, radius_m=500, alerts_enabled=False)
    (user,) = await storage.load_users()
    assert user["label"] == "Test User"
    assert (user["origin_lat"], user["origin_lon"]) == (46.5, 30.7)
    assert (user["home_label"], user["work_label"]) == ("Home", "Work")
    assert user["radius_m"] == 500 and not user["alerts_enabled"]

    # Test cursors
    await storage.set_cursors({555: 100})
    cursor = await storage.get_cursor(555)
    assert cursor == 100

    # Test notified users
    await storage.mark_user_notified(2002)
    await storage.mark_user_notified(2003)
    notified = await storage.load_notified_users()
    assert 2002 in notified
    assert 2003 in notified

    # Test gemini text cache
    await storage.set_gemini_text_cache("key1", "value1", 3600, 100)
    value = await storage.get_gemini_text_cache("key1")
    assert value == "value1"

    value = await storage.get_gemini_text_cache("nonexistent")
    assert value is None

    await storage.close()


@pytest.mark.asyncio
async def test_negative_expiry_and_invalid_slot():
    db = SQLiteStorage(":memory:")
    await db.set_geocode_cache("key", None, 60, now=1)
    assert await db.get_geocode_cache("key", now=10) == (True, None)
    assert await db.get_geocode_cache("key", now=62) == (False, None)
    await db.set_user_saved_place(1, "other", 0, 0, "invalid")
    assert await db.load_users() == []
    await db.set_cursors({})
    await db.close()
