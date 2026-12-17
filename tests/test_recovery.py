import asyncio
import time
from collections import OrderedDict
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.fernet import InvalidToken

import bot
import config
import main
from storage import SQLiteStorage
from store import Event, Store

pytestmark = pytest.mark.asyncio


class Telegram:
    def __init__(self):
        self.messages = {}
        self.handlers = []
        self.connected = False
        self.seq = 0

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return True

    async def get_dialogs(self):
        return []

    def add_event_handler(self, callback, event):
        self.handlers.append(callback)

    async def run_until_disconnected(self):
        await asyncio.Event().wait()

    async def iter_messages(self, target, limit):
        if target == "me":
            for mid in sorted(self.messages, reverse=True)[:limit]:
                yield SimpleNamespace(id=mid, raw_text=self.messages[mid])

    async def send_message(self, target, text, *, parse_mode):
        assert parse_mode is None
        assert target == "me"
        self.seq += 1
        self.messages[self.seq] = text
        return SimpleNamespace(id=self.seq)

    async def delete_messages(self, target, ids):
        for mid in ids:
            del self.messages[mid]


async def test_snapshot_encryption_and_notification_hash():
    tg = Telegram()
    snapshots = main.TelegramSnapshotStore(tg, secret="dummy", chunk_size=70, min_save_interval=0)
    data = dict(events=[], users=[{"label": "private address"}], notified_user_ids=[1])
    assert await snapshots.save(data)
    assert len(tg.messages) > 1
    assert "private address" not in "".join(tg.messages.values())
    assert not await snapshots.save(dict(data, saved_at=123))
    data["notified_user_ids"].append(2)
    assert await snapshots.save(data)
    assert await main.TelegramSnapshotStore(tg, secret="dummy").load() == data
    with pytest.raises(InvalidToken):
        await main.TelegramSnapshotStore(tg, secret="other").load()
    with pytest.raises(ValueError):
        await main.TelegramSnapshotStore(tg).save(data)


async def test_checkpoint_rollback_and_stale_snapshot(tmp_path):
    path = str(tmp_path / "state.db")
    db = SQLiteStorage(path)
    await db.init()
    ev = Event(time.time(), 1, 2, "test", "van")
    await db.checkpoint([ev], {1: 3}, [])
    with pytest.raises(TypeError):
        await db.checkpoint([], {1: 8}, [object()])
    assert await db.get_cursor(1) == 3
    assert await db.load_events(0) == [ev]
    await db.checkpoint([], {1: 5}, [])
    await db.close()
    db = SQLiteStorage(path)
    assert not await main.restore_snapshot(db, {"events": [vars(ev)], "cursors": {"1": 3}})
    assert await db.load_events(0) == []
    assert await db.get_cursor(1) == 5
    await db.close()


@pytest.mark.parametrize("reply", ["+", "да", "так"])
async def test_reply_then_short_edit(reply):
    now = time.time()
    store = Store(60)
    store.add(Event(now - 120, 1, 2, "one", "van"))
    store.add(Event(now - 120, 1, 2, "other", "checkpoint"))
    refs = OrderedDict({(1, 3): [(1, 2, "van")]})
    opts = dict(store=store, http=None, cache={}, sem=asyncio.Semaphore(1), msg_events=refs, chat_id=1)
    await main.process_group_message(reply, now, reply_to_msg_id=3, **opts)
    assert store.active()[0].confirmations == 2
    await main.process_group_message("", now, msg_id=3, is_edit=True, **opts)
    assert [e.kind for e in store.active()] == ["checkpoint"]
    assert not refs


async def test_notification_retry_and_expiry():
    now = time.time()
    watch = dict(created_ts=now, coords=[[2, 1], [3, 1]], dest_label="<A>")
    watches = {1: watch, 2: dict(watch), 3: dict(watch, created_ts=now - 3000)}
    client = AsyncMock()
    client.send_message.side_effect = [OSError(), True]
    events = [Event(now, 1, 2, "A&B", "van")]
    for _ in range(2):
        await main.notify_route_watchers(client, events, watches, {2: False})
    assert 3 not in watches
    assert client.send_message.await_count == 2
    assert "A&amp;B" in client.send_message.await_args.args[1]


async def test_lifecycle_restore_queue_retry_and_shutdown(monkeypatch, tmp_path):
    tg = Telegram()
    db = SQLiteStorage(":memory:")
    await db.init()
    await db.upsert_user(42, "user")
    await db.set_user_origin(42, 1, 2)
    for slot in ("home", "work"):
        await db.set_user_saved_place(42, slot, 3, 4, slot)
    await db.set_user_preferences(42, 500, False)
    now = time.time()
    data = dict(
        events=[vars(Event(now - 100, 1, 2, "A", "van"))],
        cursors={"1": 3},
        refs=[[1, 3, [[1, 2, "van"]]]],
        users=await db.load_users(),
        notified_user_ids=[42],
    )
    await db.close()
    await main.TelegramSnapshotStore(tg, secret="dummy").save(data)
    monkeypatch.setenv("SNAPSHOT_SECRET", "dummy")
    monkeypatch.setenv("PORT", "0")
    monkeypatch.setattr(config, "GROUPS", [1])
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "local.db"))
    monkeypatch.setattr(config, "TG_SESSION", "")
    monkeypatch.setattr(main, "TelegramClient", Mock(return_value=tg))
    monkeypatch.setattr(bot, "_NOTIFIED_NEW_USERS", set())
    monkeypatch.setattr(bot, "USER_LABELS", {})
    client = AsyncMock()
    monkeypatch.setattr(main, "Bot", Mock(return_value=client))
    monkeypatch.setattr(bot, "setup_bot_ui", AsyncMock())
    monkeypatch.setattr(bot, "report_user_error_to_admin", AsyncMock())
    original = main.process_pending_batch
    calls = []

    async def process(items, *args, **kwargs):
        calls.append(items)
        if len(calls) == 1:
            raise OSError("temporary")
        return await original(items, *args, **kwargs)

    monkeypatch.setattr(main, "process_pending_batch", process)

    class Dispatcher(dict):
        def include_router(self, router):
            assert router is bot.router

        async def start_polling(self, *args, **kwargs):
            while not self["runtime_stats"]["warmup_done"]:
                await asyncio.sleep(0.01)
            assert self["user_places"][42]["home"] == (3, 4, "home")
            assert self["user_origins"][42] == (1, 2)
            assert self["user_alerts"][42] is False and self["user_radii"][42] == 500
            assert self["store"].active()[0].place == "A"
            msg = SimpleNamespace(id=4, date=datetime.now(timezone.utc), reply_to_msg_id=3)
            await tg.handlers[0](SimpleNamespace(message=msg, chat_id=1, raw_text="+"))
            await self["store"].flush_pending()
            assert self["store"].active()[0].confirmations == 1
            msg.id = 5
            await tg.handlers[1](SimpleNamespace(message=msg, chat_id=1, raw_text=""))
            await self["store"].flush_pending()

    monkeypatch.setattr(main, "Dispatcher", Dispatcher)
    await asyncio.wait_for(main.main(), 5)
    assert not tg.connected
    client.session.close.assert_awaited_once()
    assert [[i["msg_id"] for i in batch] for batch in calls] == [[4], [4, 5]]
    restored = await main.TelegramSnapshotStore(tg, secret="dummy").load()
    assert restored["events"][0]["confirmations"] == 2
    assert restored["cursors"] == {"1": 4}
    assert restored["users"] == data["users"]


async def test_batch_failure_keeps_prior_state(monkeypatch):
    db = SQLiteStorage(":memory:")
    await db.init()
    store = Store(60)
    now = time.time()
    store.add(Event(now, 1, 2, "original", "van"))
    refs = OrderedDict({(1, 1): [(1, 2, "van")]})
    await db.checkpoint(store.active(), {1: 1}, main.serialize_refs(refs))
    batch = [
        dict(chat_id=1, msg_id=1, text="", is_edit=True, ts=now),
        dict(chat_id=1, msg_id=2, text="new message", ts=now),
    ]
    monkeypatch.setattr(main, "extract", AsyncMock(side_effect=OSError()))
    with pytest.raises(OSError):
        await main.process_pending_batch(
            batch, store, None, {}, asyncio.Semaphore(1), storage=db, msg_events=refs, use_batch=False
        )
    assert store.active() == await db.load_events(0)
    assert store.active()[0].place == "original"
    assert (1, 1) in refs and await db.get_cursor(1) == 1
    await db.close()


async def test_partial_snapshot_preserves_previous():
    tg = Telegram()
    snapshots = main.TelegramSnapshotStore(tg, secret="dummy", chunk_size=90)
    first = {"events": [], "cursors": {"1": 3}}
    assert await snapshots.save(first)
    send = tg.send_message

    async def interrupted(*args, **kwargs):
        tg.send_message = AsyncMock(side_effect=OSError())
        return await send(*args, **kwargs)

    tg.send_message = interrupted
    assert not await snapshots.save({"events": [], "cursors": {"1": 4}}, force=True)
    assert await snapshots.load() == first


async def test_history_failure_leaves_service_unready():
    class Broken:
        async def iter_messages(self, *args, **kwargs):
            raise OSError()
            yield

    stats = {"warmup_done": False}
    with pytest.raises(OSError):
        await main.warmup_history(
            Broken(), [1], 60, Store(60), None, {}, asyncio.Semaphore(1), runtime_stats=stats
        )
    assert not stats["warmup_done"]
