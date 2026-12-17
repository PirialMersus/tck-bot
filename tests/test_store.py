import time

import pytest

from store import Event, Store


@pytest.mark.asyncio
async def test_store_operations():
    """Test Store class operations"""
    store = Store(60, checkpoint_ttl_minutes=90)
    now = time.time()

    # Test add event
    ev = Event(now, 46.5, 30.7, "Test Place", "van")
    added = store.add(ev)
    assert added is True
    assert len(store.active()) == 1

    # Test duplicate detection (same threat group, close distance)
    ev2 = Event(now + 31, 46.5001, 30.7001, "Test Place 2", "van")
    added2 = store.add(ev2)
    assert added2 is False  # merged with existing
    assert store.active()[0].confirmations == 2

    # Test different kind (checkpoint) not merged with van
    ev3 = Event(now + 20, 46.5001, 30.7001, "Checkpoint", "checkpoint")
    added3 = store.add(ev3)
    assert added3 is True
    assert len(store.active()) == 2

    # Test purge
    old_ev = Event(now - 4000, 46.6, 30.8, "Old", "van")
    store.add(old_ev)
    store.purge(now)
    assert len(store.active()) == 2  # old event purged

    # Test remove_near
    removed = store.remove_near(46.5, 30.7, 300)
    assert removed >= 1

    # Test load_events
    store2 = Store(60)
    events = [Event(now, 46.5, 30.7, "A", "van"), Event(now, 46.6, 30.8, "B", "patrol")]
    loaded = store2.load_events(events)
    assert loaded == 2
