import asyncio
import datetime
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

import config
import main
from geo import GeocodeMemoryCache
from storage import SQLiteStorage
from store import Store


@pytest.mark.asyncio
async def test_main_web_app_endpoints():
    """Test web app endpoints: /api/events, /api/route, /map, /assets, /tiles"""
    import httpx
    from aiohttp.test_utils import TestClient, TestServer

    store = Store(60)
    http = httpx.AsyncClient(timeout=5.0)
    cache = GeocodeMemoryCache()
    mock_bot = AsyncMock()
    user_origins = {}
    known_users = {2002}
    user_radii = {}
    last_route_requests = {}
    active_route_watches = {}

    app = main.create_web_app(
        store,
        http,
        cache=cache,
        bot=mock_bot,
        user_origins=user_origins,
        known_users=known_users,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
    )

    async with TestClient(TestServer(app)) as client:
        # Test /api/events
        r = await client.get("/api/events")
        assert r.status == 200
        data = await r.json()
        assert "events" in data

        # Test /api/route without auth
        r = await client.post("/api/route", json={"dest_lat": 46.4270, "dest_lon": 30.7665})
        # Should return 401 or 403 since no auth
        assert r.status in (401, 403)

        # Test /map
        r = await client.get("/map")
        assert r.status == 200

    await http.aclose()


@pytest.mark.asyncio
async def test_main_warmup_history(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "dummy")
    """Test warmup_history function"""

    class MockTG:
        def __init__(self):
            self.messages = [
                type(
                    "Msg",
                    (),
                    {
                        "id": 1,
                        "date": datetime.datetime.now(datetime.timezone.utc),
                        "raw_text": "Сегедская бусик стоит",
                        "reply_to": None,
                    },
                )(),
                type(
                    "Msg",
                    (),
                    {
                        "id": 2,
                        "date": datetime.datetime.now(datetime.timezone.utc),
                        "raw_text": "Оливки у Привоза",
                        "reply_to": None,
                    },
                )(),
            ]

        async def iter_messages(self, chat_id, limit=80):
            for m in self.messages:
                yield m

    store = Store(60)
    http = httpx.AsyncClient(timeout=5.0)
    cache = GeocodeMemoryCache()
    sem = asyncio.Semaphore(2)
    storage = SQLiteStorage(":memory:")
    await storage.init()
    msg_events = OrderedDict()

    # Mock extract_batch
    orig_extract_batch = main.extract_batch
    batch_results = []

    async def fake_extract_batch(items, http=None):
        batch_results.append(items)
        return {i: [] for i, _ in items}

    main.extract_batch = fake_extract_batch

    try:
        await main.warmup_history(
            MockTG(),
            [555],
            60,
            store,
            http,
            cache,
            sem,
            storage=storage,
            msg_events=msg_events,
            limit_per_group=80,
        )
        assert len(batch_results) > 0
    finally:
        await storage.close()
        main.extract_batch = orig_extract_batch
        await http.aclose()


@pytest.mark.asyncio
async def test_main_telegram_snapshot_store():
    """Test TelegramSnapshotStore load/save"""

    class MockTG:
        def __init__(self):
            self.sent = []

        async def iter_messages(self, target, limit=60):
            for i, (_, text) in enumerate(self.sent):
                yield SimpleNamespace(id=i + 1, raw_text=text)

        async def send_message(self, target, text):
            self.sent.append((target, text))
            return type("Msg", (), {"id": len(self.sent)})()

        async def delete_messages(self, target, msg_ids):
            pass

    store = main.TelegramSnapshotStore(MockTG(), chunk_size=100)
    payload = {"v": 1, "events": [], "cursors": {}, "notified_user_ids": []}

    # Test save
    result = await store.save(payload, force=True)
    assert result is True

    # Test round trip
    loaded = await store.load()
    assert loaded == payload


@pytest.mark.asyncio
async def test_main_pending_batch_flush_edge_cases():
    pending = main.PendingGroupMessages()
    assert not pending.due()
    assert pending.take() == []
    assert await main.process_pending_batch([], Store(60), None, {}, asyncio.Semaphore(1)) == []


@pytest.mark.asyncio
async def test_http_readiness_and_bad_requests(monkeypatch):
    stats = dict(warmup_done=False)
    monkeypatch.setattr(config, "REQUIRE_WEBAPP_AUTH", False)
    monkeypatch.setattr(main, "geocode_detailed", AsyncMock(return_value=(None, "missing")))
    monkeypatch.setattr(main, "normalize_place", AsyncMock(return_value="other"))
    monkeypatch.setattr(main, "build_route", AsyncMock(side_effect=main.RouteError("offline")))
    monkeypatch.setattr(main, "_asset_cache", {})
    http = AsyncMock()
    http.get.side_effect = OSError()
    flush = AsyncMock(side_effect=OSError())
    app = main.create_web_app(Store(30), http, runtime_stats=stats, flush_pending=flush)
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/health")).status == 503
        stats["warmup_done"] = True
        assert (await client.get("/health")).status == 200
        for url, code in [
            ("/assets/missing", 404),
            ("/assets/leaflet.js", 503),
            ("/tiles/x/1/1.png", 400),
            ("/tiles/20/1/1.png", 400),
            ("/tiles/4/1/1.png", 404),
        ]:
            assert (await client.get(url)).status == code
        assert (await client.post("/api/route", data="{")).status == 400
        origin = {"lat": 1, "lon": 2}
        for bad in [
            [],
            {},
            {"origin": "missing"},
            {"origin": {"lat": 99, "lon": 0}},
            {"origin": {"lat": "x"}},
        ]:
            assert (await client.post("/api/route", json=bad)).status == 400
        assert (await client.post("/api/route", json=dict(dest_lat=1, dest_lon=2))).status == 503
        assert (
            await client.post("/api/route", json=dict(origin=origin, destination=origin, radius_m="x"))
        ).status == 502
        flush.assert_awaited_once()
        monkeypatch.setattr(config, "REQUIRE_WEBAPP_AUTH", True)
        monkeypatch.setattr(config, "BOT_TOKEN", "")
        assert (await client.get("/map")).status == 401


@pytest.mark.asyncio
async def test_route_chat_validation(monkeypatch):
    monkeypatch.setattr(main, "verify_telegram_init_data", Mock(return_value=1))
    monkeypatch.setattr(main.bot_module, "_ensure_user_registered", AsyncMock())
    report = AsyncMock()
    monkeypatch.setattr(main.bot_module, "report_user_error_to_admin", report)
    send = AsyncMock(side_effect=[(False, "offline"), RuntimeError()])
    monkeypatch.setattr(main.bot_module, "build_and_send_route_for_user", send)
    monkeypatch.setattr(main.bot_module, "USER_ORIGIN_META", {})
    origins = {1: (1, 2)}
    app = main.create_web_app(Store(30), bot=AsyncMock(), user_origins=origins)
    async with TestClient(TestServer(app)) as client:
        for change, code in [
            ({"dest_lat": "bad"}, 400),
            ({"dest_lon": 181}, 400),
            ({"origin_lat": "x", "origin_lon": 1}, 400),
            ({"origin_lat": 91, "origin_lon": 0}, 400),
            ({}, 422),
            ({}, 500),
        ]:
            data = {"dest_lat": 1, "dest_lon": 2, "init_data": "user=invalid", **change}
            assert (await client.post("/api/route", json=data)).status == code
    assert origins == {1: (1, 2)}
    report.assert_awaited_once()
