import asyncio
import datetime
import hashlib
import hmac
import io
import json
import re
import shutil
import subprocess
import time
from collections import OrderedDict
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import urlencode

from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendChatAction, SendMessage, SendPhoto, SetChatMenuButton
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import bot
import config
import extract
import geo
import main
import map_render
import routing
import webapp_auth
from geo import (
    GeocodeMemoryCache,
    circle_ring,
    haversine_m,
    min_dist_to_polyline_m,
    sample_points,
    select_detour_waypoints,
)
from storage import SQLiteStorage
from store import Event, Store


class FakeTelegramBot:
    def __init__(self, fail_user_action=False):
        self.actions = []
        self.sent_messages = []
        self.fail_user_action = fail_user_action

    async def send_chat_action(self, chat_id, action):
        if self.fail_user_action:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=chat_id, text="x"),
                message="Forbidden: bot was blocked by the user",
            )
        self.actions.append((chat_id, action))

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=900 + len(self.sent_messages))


class FakeStatusMessage:
    def __init__(self, msg_list, index):
        self._msg_list = msg_list
        self._index = index
        self.edits = []
        self.deleted = False

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)

    async def delete(self):
        self.deleted = True


class FakeMessage:
    def __init__(
        self,
        text=None,
        location=None,
        user_id=2002,
        chat_id=2002,
        username="testuser",
        first_name="Иван",
        tg_bot=None,
        fail_answer=False,
    ):
        self.text = text
        self.location = location
        self.from_user = SimpleNamespace(
            id=user_id,
            username=username,
            first_name=first_name,
            last_name="",
            full_name=first_name,
        )
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.bot = tg_bot or FakeTelegramBot()
        self.answers = []
        self.photos = []
        self.status_messages = []
        self.edits = []
        self.fail_answer = fail_answer

    async def answer(self, text, **kwargs):
        if self.fail_answer:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=self.chat.id, text=text),
                message="Forbidden: bot was blocked by the user",
            )
        self.answers.append((text, kwargs))
        st = FakeStatusMessage(self.answers, len(self.answers) - 1)
        self.status_messages.append(st)
        return st

    async def answer_photo(self, photo, caption=None, **kwargs):
        if self.fail_answer:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=self.chat.id, text=caption or ""),
                message="Forbidden: bot was blocked by the user",
            )
        self.photos.append((photo, caption, kwargs))

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))


class FakeCallback:
    """Минимальный CallbackQuery для прямых вызовов обработчиков кнопок."""

    def __init__(self, data, user_id=2002, message=None, bot=None):
        self.data = data
        self.from_user = SimpleNamespace(
            id=user_id,
            username="testuser",
            first_name="Иван",
            last_name="",
            full_name="Иван",
        )
        self.message = message
        self.bot = bot or FakeTelegramBot()
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


def _make_telegram_init_data(user_id: int, bot_token: str, auth_date: int | None = None) -> str:
    ts = int(auth_date if auth_date is not None else time.time())
    user_json = json.dumps({"id": user_id, "first_name": "Tester"}, separators=(",", ":"))
    fields = {"auth_date": str(ts), "query_id": "AAHdF6IQAAAAAN0XohDhrOrc", "user": user_json}
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_geo():
    d = haversine_m(46.4825, 30.7233, 46.4825, 30.7333)
    assert 750 < d < 800, d
    ring = circle_ring(46.48, 30.72, 350)
    assert ring[0] == ring[-1] and len(ring) == 17
    assert all(abs(haversine_m(46.48, 30.72, la, lo) - 350) < 5 for lo, la in ring[:-1])
    line = [[30.70, 46.48], [30.74, 46.48]]
    assert min_dist_to_polyline_m(46.4805, 30.72, line) < 60
    assert min_dist_to_polyline_m(46.49, 30.72, line) > 1000
    assert min_dist_to_polyline_m(46.48, 30.70, [[30.70, 46.48], [30.70, 46.48]]) < 1
    pts = sample_points(line, 3)
    assert len(pts) == 3 and pts[0][1] < pts[1][1] < pts[2][1]
    assert geo._ru_to_uk_query("улица Преображенская, 24") == "вулиця Преображенська, 24"
    assert geo._ru_to_uk_query("парка Шевченко") == "парк Шевченка"
    assert geo._normalize_ru_cases("от Привоза") == "от Привоз"
    assert geo._apply_street_renames("улица Екатерининская, 10") == "улица Європейська, 10"
    assert geo._apply_street_renames("Пушкинская, 5") == "Італійська, 5"
    assert geo._apply_street_renames("Днепропетровская дорога, 99") == "вулиця Семена Палія, 99"
    assert geo._apply_street_renames("проспект Добровольского, 100") == "проспект Володимира Великого, 100"
    assert not geo._place_type_matches("парк Шевченко", "Шевченко, Odesa")
    assert not geo._place_type_matches("парк Шевченко", "Савіцький парк, Odesa")
    assert geo._place_type_matches("парк Шевченко", "Парк Шевченка, Odesa")
    assert not geo._place_type_matches("Потёмкинская лестница", "Мир лестниц и дверей, Одеса")
    assert not geo._place_type_matches("Одесская киностудия", "Друга Одеська Церква, Одеса")
    assert not geo._place_type_matches("памятник Дюку", "Пам'ятник князю Воронцов, Одеса")
    assert not geo._place_type_matches("Городской сад", "Дюківський сад, Одеса")
    assert geo._apply_landmark_alias("ЖД Вокзал") == "Привокзальна площа, 2"
    assert geo._apply_landmark_alias("10 Апреля") == "Площа Десятого Квітня, проспект Шевченка"
    assert geo._apply_landmark_alias("парк Победы") == "Дендропарк Перемоги"
    assert geo._apply_landmark_alias("Оперного театра") == "Одеський національний академічний театр опери та балету"
    assert geo._apply_landmark_alias("отрада") == "пляж Відрада"
    assert not geo._in_city_bounds(46.197, 30.342)
    assert geo._in_city_bounds(46.622, 31.100)
    assert sample_points([], 3) == []
    assert sample_points(line, 0) == []
    assert sample_points([[30.70, 46.48], [30.70, 46.48]], 3) == []

    detour_coords = [[30.70, 46.48], [30.71, 46.488], [30.72, 46.495], [30.73, 46.489], [30.74, 46.48]]
    wps = select_detour_waypoints((46.48, 30.70), (46.48, 30.74), detour_coords, line, max_points=3)
    assert 1 <= len(wps) <= 3
    assert any(abs(p[0] - 46.495) < 0.001 for p in wps)

    mem_cache = GeocodeMemoryCache(max_size=2, ttl_seconds=60.0, negative_ttl_seconds=10.0)
    mem_cache.set_entry("a", (46.48, 30.72, "A"), now=100.0)
    mem_cache.set_entry("b", None, now=100.0)
    assert mem_cache.get_entry("a", now=101.0) == (True, (46.48, 30.72, "A"))
    assert mem_cache.get_entry("b", now=105.0) == (True, None)
    assert mem_cache.get_entry("b", now=115.0) == (False, None)
    mem_cache.set_entry("c", (46.49, 30.73, "C"), now=102.0)
    mem_cache.set_entry("d", (46.50, 30.74, "D"), now=103.0)
    assert len(mem_cache) == 2


def test_geocode():
    class FakeResp:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    class FakeHttp:
        def __init__(self):
            self.nom_calls = 0
            self.total_calls = 0

        async def get(self, url, params=None, headers=None, timeout=15):
            self.total_calls += 1
            if "nominatim" in url:
                self.nom_calls += 1
                q = params["q"]
                if "пелиас" in q or "аркгис" in q or "фолбэк" in q or "ошибка629" in q or "несуществующее" in q:
                    return FakeResp(629, [])
                if "далеко" in q:
                    return FakeResp(200, [{"lat": "50.45", "lon": "30.52", "display_name": "Київ"}])
                return FakeResp(200, [{"lat": "46.48", "lon": "30.73", "display_name": "вулиця Преображенська, Одеса"}])
            if "pelias" in url:
                q = params["text"]
                if "пелиас" in q:
                    return FakeResp(
                        200,
                        {
                            "features": [
                                {"geometry": {"coordinates": [30.72, 46.46]}, "properties": {"layer": "locality", "label": "Odesa"}},
                                {"geometry": {"coordinates": [30.71, 46.45]}, "properties": {"layer": "venue", "label": "Чужой объект"}},
                                {"geometry": {"coordinates": [30.7665, 46.4270]}, "properties": {"layer": "venue", "label": "Пляж пелиас Аркадия"}},
                            ]
                        },
                    )
                return FakeResp(200, {"features": [{"geometry": {"coordinates": [30.72, 46.46]}, "properties": {"layer": "locality", "label": "Odesa"}}]})
            if "arcgis" in url:
                q = params["SingleLine"]
                if "аркгис" in q:
                    return FakeResp(
                        200,
                        {
                            "candidates": [
                                {"score": 73, "attributes": {"Addr_type": "Locality"}, "location": {"x": 30.70, "y": 46.47}, "address": "Одеса"},
                                {"score": 91.5, "attributes": {"Addr_type": "PointAddress"}, "location": {"x": 30.7433, "y": 46.4516}, "address": "Аркгис Сегедська, 6"},
                            ]
                        },
                    )
                return FakeResp(200, {"candidates": [{"score": 73, "attributes": {"Addr_type": "Locality"}, "location": {"x": 30.70, "y": 46.47}, "address": "Одеса"}]})
            q = params["q"]
            if "фолбэк" in q:
                return FakeResp(200, {"features": [{"geometry": {"coordinates": [30.7608, 46.4318]}, "properties": {"name": "Фолбэк Аркадія", "city": "Одеса"}}]})
            if "ошибка629" in q or "несуществующее" in q:
                return FakeResp(200, {"features": []})
            return FakeResp(200, {"features": []})

    orig_sleep = asyncio.sleep
    orig_key = geo.config.ORS_API_KEY
    try:
        async def fast_sleep(_sec):
            return None

        asyncio.sleep = fast_sleep
        geo.config.ORS_API_KEY = "test-key"
        geo._nominatim_blocked_until = 0.0
        geo._last_nominatim_ts = 0.0
        geo._provider_cooldowns.clear()
        http = FakeHttp()

        async def run_cases():
            db = SQLiteStorage(":memory:")
            await db.init()
            try:
                cache = GeocodeMemoryCache()
                assert await geo.geocode(http, "", cache, storage=db) is None

                res_pelias, err_pelias = await geo.geocode_detailed(http, "пелиас", cache, storage=db)
                assert res_pelias is not None and abs(res_pelias[0] - 46.4270) < 0.001 and err_pelias == ""

                calls_before_cached = http.total_calls
                res_pelias_2, _ = await geo.geocode_detailed(http, "пелиас", cache, storage=db)
                assert res_pelias_2 == res_pelias and http.total_calls == calls_before_cached

                res_pelias_db, _ = await geo.geocode_detailed(http, "пелиас", GeocodeMemoryCache(), storage=db)
                assert res_pelias_db == res_pelias and http.total_calls == calls_before_cached

                geo._provider_cooldowns.clear()
                res_fb, err_fb = await geo.geocode_detailed(http, "фолбэк", cache, storage=db)
                assert res_fb is not None and abs(res_fb[0] - 46.4318) < 0.001 and err_fb == ""

                geo._provider_cooldowns.clear()
                res_arc, err_arc = await geo.geocode_detailed(http, "аркгис", cache, storage=db)
                assert res_arc is not None and abs(res_arc[0] - 46.4516) < 0.001 and err_arc == ""

                geo._provider_cooldowns.clear()
                res1 = await geo.geocode(http, "Преображенская улица", cache, storage=db)
                assert res1 is not None and abs(res1[0] - 46.48) < 0.001

                geo._provider_cooldowns.clear()
                geo._nominatim_blocked_until = 0.0
                res_err, reason = await geo.geocode_detailed(http, "ошибка629", cache, storage=db)
                assert res_err is None and "Nominatim: HTTP 629" in reason and "Pelias:" in reason and "ArcGIS:" in reason and "Photon:" in reason

                geo.config.ORS_API_KEY = ""
                geo._provider_cooldowns.clear()
                geo._nominatim_blocked_until = 0.0
                cache_neg = GeocodeMemoryCache()

                async def get_all_empty(url, params=None, headers=None, timeout=15):
                    http.total_calls += 1
                    if "nominatim" in url:
                        return FakeResp(200, [])
                    if "arcgis" in url:
                        return FakeResp(200, {"candidates": []})
                    return FakeResp(200, {"features": []})

                orig_get = http.get
                http.get = get_all_empty
                calls_before_neg = http.total_calls
                await geo.geocode_detailed(http, "несуществующее место абвгд", cache_neg)
                calls_after_first_neg = http.total_calls
                assert calls_after_first_neg > calls_before_neg
                assert await geo.geocode(http, "несуществующее место абвгд", cache_neg) is None
                assert http.total_calls == calls_after_first_neg
                http.get = orig_get
                geo._nominatim_blocked_until = 0.0
                geo._provider_cooldowns.clear()
                await geo.geocode_detailed(http, "преображенская", GeocodeMemoryCache())
            finally:
                await db.close()

        asyncio.run(run_cases())
    finally:
        asyncio.sleep = orig_sleep
        geo.config.ORS_API_KEY = orig_key
        geo._nominatim_blocked_until = 0.0
        geo._last_nominatim_ts = 0.0
        geo._provider_cooldowns.clear()


def test_store_and_sqlite():
    s = Store(60)
    now = time.time()
    assert s.add(Event(now - 120, 46.48, 30.72, "Привоз", "van"), now)
    assert not s.add(Event(now - 30, 46.4801, 30.7201, "Привоз, вул. Пантелеймонівська", "patrol"), now)
    assert s.items[0].confirmations == 2 and "Пантелеймонівська" in s.items[0].place
    assert not s.add(Event(now - 4000, 46.5, 30.7, "old", "van"), now)
    assert len(s.active(now)) == 1
    assert s.remove_near(46.4802, 30.7202, 300, cleared_ts=now - 500) == 0
    assert s.remove_near(46.4802, 30.7202, 300, cleared_ts=now) == 1 and not s.active(now)
    s.add(Event(now - 3000, 46.48, 30.72, "A", "van"), now)
    assert not s.active(now + 1000)

    s_cp = Store(60, checkpoint_ttl_minutes=90)
    assert not s_cp.add(Event(now - 70 * 60, 46.48, 30.72, "OldVan", "van"), now)
    assert s_cp.add(Event(now - 75 * 60, 46.49, 30.73, "Checkpoint75", "checkpoint"), now)
    assert s_cp.add(Event(now - 20 * 60, 46.47, 30.71, "FreshVan", "van"), now)
    assert len(s_cp.active(now)) == 2
    assert len(s_cp.active_overview(now)) == 2
    assert s_cp.remove_near(46.49, 30.73, 200, target_kinds={"van", "patrol"}) == 0
    assert s_cp.remove_near(46.49, 30.73, 200, target_kinds={"checkpoint"}) == 1
    assert not s_cp.add(Event(now - 95 * 60, 46.46, 30.70, "OldCheckpoint", "checkpoint"), now)

    # Новые окна: ТЦК и патрули ТЦК — 30 минут, блокпосты — 60 минут.
    s_windows = Store(30, checkpoint_ttl_minutes=60)
    assert s_windows.add(Event(now - 29 * 60, 46.51, 30.71, "ТЦК свежий", "van"), now)
    assert not s_windows.add(Event(now - 31 * 60, 46.52, 30.72, "ТЦК старый", "patrol"), now)
    assert s_windows.add(Event(now - 59 * 60, 46.53, 30.73, "БП свежий", "checkpoint"), now)
    assert not s_windows.add(Event(now - 61 * 60, 46.54, 30.74, "БП старый", "checkpoint"), now)
    assert len(s_windows.active(now)) == 2
    assert not s_windows.active(now + 2 * 60)

    async def check_sqlite():
        db = SQLiteStorage(":memory:")
        await db.init()
        try:
            await db.save_events([Event(now - 60, 46.48, 30.72, "Дерибасівська", "van", confirmations=3)])
            loaded = await db.load_events(now - 3600)
            assert len(loaded) == 1 and loaded[0].confirmations == 3 and loaded[0].place == "Дерибасівська"
            await db.upsert_user(101, "Alex (@alex, id: 101)")
            await db.set_user_origin(101, 46.48, 30.72)
            await db.set_user_saved_place(101, "home", 46.47, 30.73, "Преображенська 24")
            await db.set_user_preferences(101, radius_m=500, alerts_enabled=False)
            users = await db.load_users()
            assert len(users) == 1 and users[0]["radius_m"] == 500 and users[0]["alerts_enabled"] == 0
            assert users[0]["home_label"] == "Преображенська 24"
            await db.save_support_target(555, 101)
            assert await db.get_support_target(555) == 101
            await db.set_gemini_text_cache("normalize:преображенка 24", "вул. Преображенська, 24", ttl_seconds=3600, max_entries=10)
            assert await db.get_gemini_text_cache("normalize:преображенка 24") == "вул. Преображенська, 24"
            assert await db.get_gemini_text_cache("normalize:нет такого") is None
            assert await db.get_gemini_text_cache("normalize:преображенка 24", now=now + 7200) is None
            # Реестр уведомлений: первый захват — True, повторный — False,
            # и удаление юзера реестр не трогает (вернувшийся не «новый»).
            assert await db.mark_user_notified(101) is True
            assert await db.mark_user_notified(101) is False
            await db.delete_user(101)
            assert await db.load_users() == []
            assert await db.load_notified_users() == [101]
            assert await db.mark_user_notified(101) is False
        finally:
            await db.close()

    asyncio.run(check_sqlite())


def test_extract_all():
    assert not extract.should_analyze_message("ок")
    assert not extract.should_analyze_message("где сейчас стоят?")
    assert not extract.should_analyze_message("https://t.me/some_channel")
    assert extract.should_analyze_message("Бусик на Привозе стоит")
    assert extract.should_analyze_message("Кто знает как там на Аркадии? Пишут что чисто уехали")

    assert extract.classify_reply_action("уехали") == "cleared"
    assert extract.classify_reply_action("Чисто!") == "cleared"
    assert extract.classify_reply_action("не уехали") is None
    assert extract.classify_reply_action("уехали?") is None
    assert extract.classify_reply_action("актуально, еще стоят") == "confirm"
    assert extract.classify_reply_action("++") == "confirm"

    raw = '```json\n{"events":[{"place":"Привоз","place_normalized":"Привоз, Одеса","kind":"VAN?","status":"cleared","minutes_ago":"15"},{"foo":1}]}\n```'
    ev = extract.clean(extract._loads(raw))
    assert len(ev) == 1 and ev[0]["kind"] == "van" and ev[0]["status"] == "cleared" and ev[0]["minutes_ago"] == 15
    assert extract.clean(extract._loads("мусор")) == []
    assert "обычные патрули полиции" in extract.SYSTEM
    assert "патрули именно ТЦК" in extract.BATCH_SYSTEM

    # Обычные/полицейские патрули не становятся отметками, а патруль ТЦК остаётся.
    assert extract._fallback_extract_local("Полиция патрулирует Дерибасную") == []
    assert extract._fallback_extract_local("Полицейский патруль на Дерибасной") == []
    patrol_tck = extract._fallback_extract_local("Патруль ТЦК #Дерибасная")
    assert len(patrol_tck) == 1 and patrol_tck[0]["kind"] == "patrol"
    # Страховка на случай, если модель всё же вернула полицейский патруль.
    cleaned = extract._drop_non_tck_police_events(
        [{"kind": "patrol"}, {"kind": "checkpoint"}],
        "Полиция патрулирует Дерибасную",
    )
    assert [item["kind"] for item in cleaned] == ["checkpoint"]
    cleaned_tck = extract._drop_non_tck_police_events(
        [{"kind": "patrol"}],
        "Полиция пишет, что патруль ТЦК на Дерибасной",
    )
    assert [item["kind"] for item in cleaned_tck] == ["patrol"]

    orig_client = extract._get_client
    orig_sleep = asyncio.sleep
    orig_gemini_key = extract.config.GEMINI_API_KEY
    try:
        async def fast_sleep(_sec):
            return None

        asyncio.sleep = fast_sleep
        extract.config.GEMINI_API_KEY = "test-gemini-key"

        class FakeResp:
            def __init__(self, text_out, status_code=200, fail=False):
                self._text = text_out
                self.status_code = status_code
                self._fail = fail

            def raise_for_status(self):
                if self._fail or self.status_code >= 400:
                    raise RuntimeError(f"http error {self.status_code}")

            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": self._text}]}}]}

        class FakeClient:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = []

            async def post(self, url, headers=None, params=None, json=None, **kwargs):
                self.calls.append((url, headers))
                item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
                return item

        c_retry = FakeClient(
            [
                FakeResp("", status_code=429),
                FakeResp("", status_code=429),
                FakeResp("", status_code=429),
                FakeResp('{"events":[{"place":"Аркадія","place_normalized":"Аркадія, Одеса","kind":"checkpoint","status":"active","minutes_ago":5}]}'),
            ]
        )
        extract._gemini_cooldown_until = {}
        extract._get_client = lambda: c_retry
        items = asyncio.run(extract.extract("Блокпост Аркадия 5 минут назад"))
        assert len(items) == 1 and items[0]["kind"] == "checkpoint"
        assert c_retry.calls[-1][1].get("x-goog-api-key") == "test-gemini-key"
        extract._gemini_cooldown_until = {}

        c_batch = FakeClient(
            [
                FakeResp(
                    '{"results":[{"id":0,"events":[{"place":"Сегедська","place_normalized":"Сегедська, Одеса","kind":"van","status":"active","minutes_ago":2}]},{"id":1,"events":[]}]}'
                )
            ]
        )
        extract._get_client = lambda: c_batch
        batch_res = asyncio.run(extract.extract_batch([(0, "Сегедская бусик"), (1, "просто текст")]))
        assert 0 in batch_res and len(batch_res[0]) == 1 and batch_res[1] == []

        extract._normalize_cache.clear()
        extract._route_points_cache.clear()
        for _vals in extract.GEMINI_STATS.values():
            for _k in _vals:
                _vals[_k] = 0

        c_norm = FakeClient([FakeResp("вул. Преображенська, 24")])
        extract._get_client = lambda: c_norm
        assert asyncio.run(extract.normalize_place("преображенка 24")) == "вул. Преображенська, 24"
        # Повтор той же улицы (другой регистр/пробелы) — из кэша, без нового запроса.
        assert asyncio.run(extract.normalize_place("  ПРЕОБРАЖЕНКА   24 ")) == "вул. Преображенська, 24"
        assert len(c_norm.calls) == 1
        assert extract.GEMINI_STATS["calls"]["normalize_place"] == 1
        assert extract.GEMINI_STATS["cache_hits"]["normalize_place"] == 1

        c_route = FakeClient([FakeResp('{"origin":"Преображенська, 24","destination":"Парк Шевченка"}')])
        extract._get_client = lambda: c_route
        assert asyncio.run(extract.extract_route_points("от центра к парку")) == ("Преображенська, 24", "Парк Шевченка")
        assert asyncio.run(extract.extract_route_points("ОТ ЦЕНТРА К ПАРКУ")) == ("Преображенська, 24", "Парк Шевченка")
        assert len(c_route.calls) == 1
        assert extract.GEMINI_STATS["calls"]["extract_route_points"] == 1
        assert extract.GEMINI_STATS["cache_hits"]["extract_route_points"] == 1

        # Одновременные одинаковые запросы не плодят дубли в Gemini:
        # второй ждёт первый на singleflight-ключе и берёт результат из кэша.
        async def check_singleflight():
            extract._normalize_cache.clear()

            class SlowClient(FakeClient):
                async def post(self, url, headers=None, params=None, json=None, **kwargs):
                    self.calls.append((url, headers))
                    await orig_sleep(0.05)
                    return FakeResp("вул. Фонтанська, 1")

            c_slow = SlowClient([FakeResp("unused")])
            extract._get_client = lambda: c_slow
            results = await asyncio.gather(
                extract.normalize_place("фонтанка 1"),
                extract.normalize_place("Фонтанка 1"),
            )
            assert results == ["вул. Фонтанська, 1", "вул. Фонтанська, 1"]
            assert len(c_slow.calls) == 1
            assert not extract._singleflight_locks and not extract._singleflight_users

        asyncio.run(check_singleflight())

        # Второй уровень кэша — SQLite: значение подхватывается оттуда
        # и заполняет память, запрос в Gemini не уходит вообще.
        async def check_storage_text_cache():
            from storage import SQLiteStorage

            db = SQLiteStorage(":memory:")
            await db.init()
            try:
                await db.set_gemini_text_cache(
                    extract._text_cache_key("normalize_place", "дерибасовская"),
                    "вул. Дерибасівська (из SQLite)",
                    ttl_seconds=3600,
                    max_entries=10,
                )
                extract._normalize_cache.clear()
                c_cached = FakeClient([FakeResp("совсем другой адрес")])
                extract._get_client = lambda: c_cached
                assert await extract.normalize_place("Дерибасовская", storage=db) == "вул. Дерибасівська (из SQLite)"
                assert c_cached.calls == []
                assert await extract.normalize_place("  ДЕРИБАСОВСКАЯ ") == "вул. Дерибасівська (из SQLite)"
                assert c_cached.calls == []
            finally:
                await db.close()

        asyncio.run(check_storage_text_cache())

        c_fail = FakeClient([FakeResp("", fail=True)])
        extract._get_client = lambda: c_fail
        # Gemini упал — теперь срабатывает локальный fallback, а не пустой результат.
        fb = asyncio.run(extract.extract("Бусик на Привозе"))
        assert len(fb) == 1 and "ривоз" in fb[0]["place_normalized"]
        assert extract.GEMINI_STATS["calls"]["extract"] >= 1
        assert asyncio.run(extract.normalize_place("тест")) == ""
        assert asyncio.run(extract.extract_route_points("тест")) is None
        # Неудачи не кэшируем: следующий такой же запрос снова дёргает API.
        calls_before = len(c_fail.calls)
        assert asyncio.run(extract.normalize_place("тест")) == ""
        assert len(c_fail.calls) > calls_before
    finally:
        asyncio.sleep = orig_sleep
        extract._get_client = orig_client
        extract.config.GEMINI_API_KEY = orig_gemini_key
        extract._normalize_cache.clear()
        extract._route_points_cache.clear()
        extract._singleflight_locks.clear()
        extract._singleflight_users.clear()
        for _vals in extract.GEMINI_STATS.values():
            for _k in _vals:
                _vals[_k] = 0


def test_parse_route_parts():
    assert bot.parse_route_parts("ул. Преображенская, 24 на парк Шевченко") == ("ул. Преображенская, 24", "парк Шевченко")
    assert bot.parse_route_parts("ул. Преображенская, 24 -> парк Шевченко") == ("ул. Преображенская, 24", "парк Шевченко")
    assert bot.parse_route_parts("ул. Преображенская, 24 → парк Шевченко") == ("ул. Преображенская, 24", "парк Шевченко")
    assert bot.parse_route_parts("ул. Преображенская, 24 => парк Шевченко") == ("ул. Преображенская, 24", "парк Шевченко")
    assert bot.parse_route_parts("ул. Преображенская, 24 — парк Шевченко") == ("ул. Преображенская, 24", "парк Шевченко")
    assert bot.parse_route_parts("от Привоза до Аркадии") == ("Привоза", "Аркадии")
    assert bot.parse_route_parts("с Таирова на Поскот") == ("Таирова", "Поскот")
    assert bot.parse_route_parts("ТЦ на Семёна Палия") is None
    assert bot.parse_route_parts("Аркадия") is None
    assert bot.parse_route_parts("") is None


def test_routing():
    fast_clean = routing.Route(4000, 480, [[30.70, 46.48], [30.72, 46.49], [30.74, 46.48]])
    slow_clean = routing.Route(7200, 960, [[30.70, 46.48], [30.72, 46.51], [30.74, 46.48]])
    assert not routing._is_better_route(fast_clean, [], slow_clean, [])
    assert routing._is_better_route(slow_clean, [], fast_clean, [])

    orig_osrm = routing._osrm
    orig_osrm_points = routing._osrm_points
    orig_ors = routing._ors_avoid_route
    orig_ors_basic = routing._ors_basic_route
    try:
        async def fake_osrm_with_alt(http, o, d, alternatives=False):
            if not alternatives:
                return [routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])]
            return [
                routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]]),
                routing.Route(6200, 720, [[30.70, 46.48], [30.72, 46.49], [30.74, 46.48]]),
                routing.Route(8800, 1200, [[30.70, 46.48], [30.72, 46.505], [30.74, 46.48]]),
            ]

        async def fake_ors_none(http, o, d, events, radius_m, hits=None, baseline_coords=None):
            return None

        routing._osrm = fake_osrm_with_alt
        routing._ors_avoid_route = fake_ors_none
        now = time.time()
        on_route = Event(now, 46.48, 30.72, "X", "van")
        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert res.detoured and res.hits == [on_route] and not res.still and res.route.distance_m == 6200

        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [], 350))
        assert not res.detoured and not res.hits

        async def fake_osrm_only_bad(http, o, d, alternatives=False):
            return [routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])]

        async def fake_ors_clean(http, o, d, events, radius_m, hits=None, baseline_coords=None):
            return routing.Route(6800, 800, [[30.70, 46.48], [30.72, 46.495], [30.74, 46.48]])

        routing._osrm = fake_osrm_only_bad
        routing._ors_avoid_route = fake_ors_clean
        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert res.detoured and not res.still

        async def fake_osrm_points_via(http, points, alternatives=False):
            if len(points) == 3 and points[1][0] > 46.48:
                return [routing.Route(6900, 810, [[30.70, 46.48], [points[1][1], points[1][0]], [30.74, 46.48]])]
            return [routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])]

        routing._ors_avoid_route = fake_ors_none
        routing._osrm_points = fake_osrm_points_via
        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert res.detoured and not res.still

        async def fake_osrm_down(http, o, d, alternatives=False):
            raise routing.RouteError("OSRM HTTP 503")

        async def fake_ors_basic_ok(http, o, d):
            return routing.Route(5100, 620, [[30.70, 46.48], [30.72, 46.495], [30.74, 46.48]])

        routing._osrm = fake_osrm_down
        routing._ors_basic_route = fake_ors_basic_ok
        res_fb = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert not res_fb.hits

        at_origin = Event(now, 46.48, 30.70, "Origin", "van")
        polys = routing._build_avoid_polygons((46.48, 30.70), (46.48, 30.74), [at_origin, on_route], 350)
        assert len(polys) == 1

        routing._ors_avoid_route = orig_ors
        orig_post = routing._ors_post_avoid
        orig_key = routing.config.ORS_API_KEY
        try:
            routing.config.ORS_API_KEY = "test-key"
            post_calls = []

            async def fake_post(http, o, d, polygons):
                post_calls.append(len(polygons))
                if len(post_calls) == 1:
                    return None
                return routing.Route(7100, 820, [[30.70, 46.48], [30.72, 46.495], [30.74, 46.48]])

            routing._ors_post_avoid = fake_post
            adaptive_rt = asyncio.run(routing._ors_avoid_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350, hits=[on_route]))
            assert adaptive_rt is not None and len(post_calls) == 2
        finally:
            routing._ors_post_avoid = orig_post
            routing.config.ORS_API_KEY = orig_key
    finally:
        routing._osrm = orig_osrm
        routing._osrm_points = orig_osrm_points
        routing._ors_avoid_route = orig_ors
        routing._ors_basic_route = orig_ors_basic


def test_map_render():
    orig_fetch = map_render._fetch_tile
    try:
        async def fake_tile(http, z, x, y):
            return Image.new("RGBA", (256, 256), (235, 240, 245, 255))

        map_render._fetch_tile = fake_tile
        now = time.time()
        events = [
            Event(now - 300, 46.445, 30.745, "ул. Дерибасовская", "van", confirmations=2),
            Event(now - 600, 46.455, 30.750, "пр. Шевченко", "checkpoint"),
        ]
        for still_list, detoured in [([], True), ([events[0]], True), ([events[0]], False), ([], False)]:
            res = routing.Result(
                route=routing.Route(3200, 420, [[30.740, 46.435], [30.735, 46.450], [30.748, 46.462]]),
                baseline=routing.Route(2600, 360, [[30.740, 46.435], [30.745, 46.445], [30.748, 46.462]]),
                hits=[events[0]] if (detoured or still_list) else [],
                still=still_list,
                detoured=detoured,
            )
            img_bytes = asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350))
            assert img_bytes is not None and img_bytes.startswith(b"\xff\xd8\xff")
            img = Image.open(io.BytesIO(img_bytes))
            assert img.size == (map_render.MAP_WIDTH, map_render.MAP_HEIGHT)

        # Обзорная картинка — без подписей улиц вообще (только номерные
        # метки): плашки на живой подложке дают кашу.
        _orig_draw_labels = map_render._draw_event_markers_and_labels
        _captured_label_kwargs: dict = {}

        def _spy_draw_labels(*args, **kwargs):
            _captured_label_kwargs.update(kwargs)
            return _orig_draw_labels(*args, **kwargs)

        map_render._draw_event_markers_and_labels = _spy_draw_labels
        try:
            ev_map_bytes = asyncio.run(map_render.render_events_map(object(), events, 350, city_center=(46.4825, 30.7233)))
        finally:
            map_render._draw_event_markers_and_labels = _orig_draw_labels
        assert ev_map_bytes is not None and ev_map_bytes.startswith(b"\xff\xd8\xff")
        ev_img = Image.open(io.BytesIO(ev_map_bytes))
        assert ev_img.size == (map_render.MAP_WIDTH, map_render.MAP_HEIGHT)
        assert _captured_label_kwargs.get("label_limit") == 0
        assert _captured_label_kwargs.get("numbered") is True
        assert asyncio.run(map_render.render_events_map(object(), [], 350)) is None
        assert asyncio.run(map_render.render_events_map(None, events, 350)) is None

        # Шапка обзорной карты: сначала всего и по типам, потом «на карте»,
        # в конце — сколько из всех свежих (не наоборот, иначе читается
        # как будто все показанное свежее).
        hud_events = [
            Event(now - 60, 46.48, 30.72, "вулиця А", "van"),
            Event(now - 1800, 46.49, 30.73, "вулиця Б", "patrol"),
            Event(now - 3000, 46.50, 30.74, "вулиця В", "checkpoint"),
        ]
        hud_detail = map_render._events_hud_detail(hud_events, 2, now=now)
        assert hud_detail.startswith("Активных всего: 3 (ТЦК: 2, БП: 1)")
        assert "на карте: 2" in hud_detail and "из них свежих (<15 мин): 1" in hud_detail
        assert hud_detail.index("Активных всего") < hud_detail.index("на карте") < hud_detail.index("из них свежих")

        # Плашка при полном перекрытии: без allow_overlap пропускается,
        # с ним — рисуется в любом случае (подписи нужны у всех меток).
        from PIL import ImageDraw as _ImageDraw

        _img = Image.new("RGBA", (map_render.MAP_WIDTH, map_render.MAP_HEIGHT), (255, 255, 255, 255))
        _draw = _ImageDraw.Draw(_img)
        _full_cover = [(0, 0, map_render.MAP_WIDTH, map_render.MAP_HEIGHT)]
        assert map_render._place_pill_label(_draw, 600, 450, "1. вул. Тестова", map_render._load_font(15, bold=True), (220, 38, 38, 232), list(_full_cover)) is False
        assert map_render._place_pill_label(_draw, 600, 450, "1. вул. Тестова", map_render._load_font(15, bold=True), (220, 38, 38, 232), list(_full_cover), allow_overlap=True) is True
        # С порогом перекрытия: при полном занятии карты плашка не рисуется.
        assert map_render._place_pill_label(_draw, 600, 450, "1. вул. Тестова", map_render._load_font(15, bold=True), (220, 38, 38, 232), list(_full_cover), allow_overlap=True, max_overlap_area=0) is False
        assert map_render._place_pill_label(_draw, 600, 450, "1. вул. Тестова", map_render._load_font(15, bold=True), (220, 38, 38, 232), list(_full_cover), allow_overlap=True, max_overlap_area=10**9) is True

        # Плотная сетка меток: подпись отрисована у каждой (occupied =
        # боксы меток + боксы плашек), а не у первых нескольких, как раньше.
        _cluster = [
            (Event(now - 300, 46.48, 30.72, f"вулиця Тестова {i}", "checkpoint" if i % 3 == 0 else "van"), 300 + (i % 5) * 95, 250 + (i // 5) * 95)
            for i in range(25)
        ]
        _overlay = Image.new("RGBA", (map_render.MAP_WIDTH, map_render.MAP_HEIGHT), (0, 0, 0, 0))
        _occupied: list = []
        map_render._draw_event_markers_and_labels(
            _ImageDraw.Draw(_overlay),
            _cluster,
            _occupied,
            map_render._load_font(16, bold=True),
            map_render._load_font(19, bold=True),
            now,
            label_limit=None,
            numbered=True,
            show_age=False,
        )
        assert len(_occupied) == 2 * len(_cluster)

        # Селективный режим функции (короткая подпись без номера, порог
        # перекрытия): подписей не меньше 20 из 25, и ни одна не залезает
        # на метки сильнее порога. На обзорной картинке он больше не
        # используется — там label_limit=0, см. проверку выше.
        _occupied2: list = []
        map_render._draw_event_markers_and_labels(
            _ImageDraw.Draw(_overlay),
            _cluster,
            _occupied2,
            map_render._load_font(18, bold=True),
            map_render._load_font(16, bold=True),
            now,
            label_limit=None,
            numbered=True,
            show_age=False,
            place_limit=18,
            label_prefix_number=False,
            max_overlap_area=300,
        )
        _marker_rects = _occupied2[: len(_cluster)]
        _label_rects = _occupied2[len(_cluster) :]
        assert len(_label_rects) >= 20
        for _rect in _label_rects:
            assert sum(map_render._overlap_area(_rect, _m) for _m in _marker_rects) <= 300

        overview_pool = [
            Event(now - 60, 46.4825, 30.7233, "Одеса", "checkpoint"),
            Event(now - 120, 46.445, 30.745, "вулиця Сегедська, Одеса", "van"),
            Event(now - 180, 46.4451, 30.7451, "Сегедська 2, Одеса", "van"),
            Event(now - 240, 46.455, 30.750, "Французький бульвар, Одеса", "checkpoint"),
            Event(now - 300, 46.622, 31.100, "вулиця Новобілярська, Южне", "patrol"),
        ]
        deduped, focus = map_render.prepare_overview_events(overview_pool, (46.4825, 30.7233))
        assert all(ev.place != "Одеса" for ev in deduped)
        assert len(deduped) == 3
        assert len(focus) == 2

        # Маршрутная картинка — тоже без подписей улиц у меток.
        _captured_label_kwargs.clear()
        map_render._draw_event_markers_and_labels = _spy_draw_labels
        try:
            route_map_bytes = asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350))
        finally:
            map_render._draw_event_markers_and_labels = _orig_draw_labels
        assert route_map_bytes is not None and route_map_bytes.startswith(b"\xff\xd8\xff")
        assert _captured_label_kwargs.get("label_limit") == 0
        assert _captured_label_kwargs.get("numbered") is False

        async def fail_tile(http, z, x, y):
            return None

        map_render._fetch_tile = fail_tile
        assert asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350)) is None
    finally:
        map_render._fetch_tile = orig_fetch


def test_warmup_history_and_replies():
    orig_extract = main.extract
    orig_geocode = main.geocode
    try:
        now = time.time()

        class FakeMsg:
            def __init__(self, msg_id, ts, text, reply_to_msg_id=None):
                self.id = msg_id
                self.date = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
                self.raw_text = text
                self.reply_to = SimpleNamespace(reply_to_msg_id=reply_to_msg_id) if reply_to_msg_id else None

        class FakeTg:
            async def iter_messages(self, chat_id, limit=80):
                if chat_id == 999:
                    raise RuntimeError("chat unavailable")
                yield FakeMsg(14, now - 60, "уехали", reply_to_msg_id=11)
                yield FakeMsg(13, now - 120, "Блокпост Аркадия")
                yield FakeMsg(12, now - 300, "Сегедская чисто уехали")
                yield FakeMsg(11, now - 400, "Бусик на Екатерининской")
                yield FakeMsg(10, now - 600, "Сегедская бусик")
                yield FakeMsg(9, now - 5000, "Слишком старое сообщение")

        async def fake_extract(text):
            if "Аркадия" in text:
                return [{"place": "Аркадия", "place_normalized": "Аркадія, Одеса", "kind": "checkpoint", "status": "active", "minutes_ago": 0}]
            if "Екатерининской" in text:
                return [{"place": "Екатерининская", "place_normalized": "Європейська, Одеса", "kind": "van", "status": "active", "minutes_ago": 0}]
            if "уехали" in text:
                return [{"place": "Сегедская", "place_normalized": "Сегедська, Одеса", "kind": "van", "status": "cleared", "minutes_ago": 0}]
            if "бусик" in text:
                return [{"place": "Сегедская", "place_normalized": "Сегедська, Одеса", "kind": "van", "status": "active", "minutes_ago": 0}]
            return []

        async def fake_geocode(http, place, cache):
            if "Аркад" in place:
                return (46.43, 30.76, "Аркадія")
            if "Сегед" in place:
                return (46.45, 30.74, "Сегедська")
            if "Європ" in place or "Екатерин" in place:
                return (46.483, 30.739, "Європейська")
            return None

        main.extract = fake_extract
        main.geocode = fake_geocode
        store = Store(60, checkpoint_ttl_minutes=90)
        sem = asyncio.Semaphore(2)
        msg_events = OrderedDict()
        asyncio.run(main.warmup_history(FakeTg(), [100, 999], 90, store, None, {}, sem, msg_events=msg_events))
        active = store.active()
        assert len(active) == 1 and active[0].place == "Аркадія, Одеса"

        fake_bot = FakeTelegramBot()
        watches = {
            2002: {
                "coords": [[30.75, 46.43], [30.77, 46.43]],
                "dest_label": "Аркадия",
                "radius_m": 400,
                "created_ts": now,
                "alerted": set(),
            }
        }
        asyncio.run(main.notify_route_watchers(fake_bot, active, watches, {2002: True}))
        assert len(fake_bot.sent_messages) == 1 and "Новая отметка на вашем маршруте" in fake_bot.sent_messages[0][1]
    finally:
        main.extract = orig_extract
        main.geocode = orig_geocode


def test_pending_batch_flush():
    orig_extract_batch = main.extract_batch
    orig_extract = main.extract
    orig_geocode = main.geocode
    batch_calls = []
    single_calls = []

    async def fake_batch(items, http=None):
        batch_calls.append(list(items))
        out = {}
        for idx, text in items:
            if "Сегедская" in text:
                out[idx] = [{"place": "Сегедская", "place_normalized": "Сегедська, Одеса", "kind": "van", "status": "active", "minutes_ago": 0}]
            elif "Привоза" in text:
                out[idx] = [{"place": "Привоз", "place_normalized": "Привоз, Одеса", "kind": "van", "status": "active", "minutes_ago": 0}]
        return out

    async def fake_extract(text, http=None):
        single_calls.append(text)
        return []

    async def fake_geocode(http, place, cache, storage=None):
        if "Сегед" in place:
            return (46.45, 30.74, "Сегедська")
        if "Привоз" in place:
            return (46.47, 30.72, "Привоз")
        return None

    class FakeStorage:
        def __init__(self):
            self.cursors = {}

        async def save_events(self, events):
            pass

        async def checkpoint(self, events, cursors, refs):
            self.cursors.update(cursors)

    def item(text, msg_id, ts, reply_to_msg_id=None, is_edit=False):
        return {"text": text, "ts": ts, "chat_id": 555, "msg_id": msg_id, "reply_to_msg_id": reply_to_msg_id, "is_edit": is_edit}

    try:
        main.extract_batch = fake_batch
        main.extract = fake_extract
        main.geocode = fake_geocode
        now = time.time()

        # Логика окна: не due раньше 120 c, due по истечении; 15 штук — сразу.
        buf = main.PendingGroupMessages(max_wait_seconds=120.0, batch_size=15)
        buf.enqueue(item("Сегедская бусик", 1, now))
        assert len(buf) == 1
        queued_at = buf._items[0]["_queued_at"]
        assert not buf.due(queued_at + 119)
        assert buf.due(queued_at + 120)
        for i in range(14):
            buf.enqueue(item("Сегедская бусик", 2 + i, now))
        assert buf.due(queued_at)
        taken = buf.take()
        assert len(taken) == 15 and len(buf) == 0

        # Батч из двух сообщений (в т.ч. сленговое «оливки у Привоза») — один
        # вызов extract_batch, ни одного одиночного extract.
        store = Store(60, checkpoint_ttl_minutes=90)
        sem = asyncio.Semaphore(2)
        msg_events = OrderedDict()
        items = [
            item("Сегедская бусик стоит", 1, now),
            item("Оливки на углу Привоза стоят", 2, now + 5),
        ]
        fake_storage = FakeStorage()
        added = asyncio.run(main.process_pending_batch(items, store, None, {}, sem, storage=fake_storage, msg_events=msg_events))
        assert len(batch_calls) == 1 and len(batch_calls[0]) == 2
        assert single_calls == []
        assert len(added) == 2 and len(store.active()) == 2
        assert fake_storage.cursors == {555: 2}

        # Реплай «уехали» в том же буфере: снимает свою отметку локально,
        # в батч и в одиночный extract не попадает.
        batch_calls.clear()
        store2 = Store(60, checkpoint_ttl_minutes=90)
        msg_events2 = OrderedDict()
        items2 = [
            item("Сегедская бусик стоит", 1, now),
            item("уехали", 2, now + 10, reply_to_msg_id=1),
        ]
        asyncio.run(main.process_pending_batch(items2, store2, None, {}, sem, msg_events=msg_events2))
        assert len(batch_calls) == 1 and len(batch_calls[0]) == 1
        assert single_calls == []
        assert not store2.active()

        # Warmup с курсором выше всей истории: ничего не собирает и не зовёт
        # ни батч, ни одиночный extract — повторные запросы не тратятся.
        batch_calls.clear()
        single_calls.clear()

        class CursorMsg:
            def __init__(self, msg_id, ts, text):
                self.id = msg_id
                self.date = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
                self.raw_text = text
                self.reply_to = None

        class CursorTg:
            async def iter_messages(self, chat_id, limit=80):
                yield CursorMsg(10, now - 60, "Сегедская бусик стоит")
                yield CursorMsg(9, now - 120, "Сегедская бусик стоит")

        class CursorStorage(FakeStorage):
            async def get_cursor(self, chat_id):
                return 999

        store3 = Store(60, checkpoint_ttl_minutes=90)
        asyncio.run(
            main.warmup_history(
                CursorTg(), [555], 90, store3, None, {}, sem,
                storage=CursorStorage(), msg_events=OrderedDict(),
            )
        )
        assert batch_calls == [] and single_calls == []
        assert not store3.active()
    finally:
        main.extract_batch = orig_extract_batch
        main.extract = orig_extract
        main.geocode = orig_geocode


def test_chat_cursor_storage():
    async def run():
        storage = SQLiteStorage(":memory:")
        await storage.init()
        try:
            assert await storage.get_cursor(555) == 0
            await storage.set_cursors({555: 42, 777: 7})
            assert await storage.get_cursor(555) == 42
            assert await storage.get_cursor(777) == 7
            await storage.set_cursors({555: 41})
            assert await storage.get_cursor(555) == 42
        finally:
            await storage.close()

    asyncio.run(run())


def test_telegram_snapshot_store():
    class FakeSnapMsg:
        def __init__(self, msg_id, text):
            self.id = msg_id
            self.raw_text = text
            self.text = text

    class FakeSnapTg:
        def __init__(self):
            self.messages = []
            self.deleted = []
            self._next_id = 100

        async def iter_messages(self, entity, limit=60):
            for msg in reversed(self.messages):
                yield msg

        async def send_message(self, entity, text):
            self._next_id += 1
            msg = FakeSnapMsg(self._next_id, text)
            self.messages.append(msg)
            return msg

        async def delete_messages(self, entity, ids):
            self.deleted.extend(ids)
            self.messages = [m for m in self.messages if m.id not in set(ids)]

    def make_payload(events_count, saved_at):
        return {
            "v": 1,
            "saved_at": saved_at,
            "events": [
                {
                    "ts": 1700000000.0 + i,
                    "lat": 46.48,
                    "lon": 30.72,
                    "place": f"вулиця Довга Назва Номер {i}, Одеса",
                    "kind": "van",
                    "confirmations": 1,
                }
                for i in range(events_count)
            ],
            "cursors": {"-100123": 4242},
        }

    async def run():
        tg = FakeSnapTg()
        store1 = main.TelegramSnapshotStore(tg, chunk_size=200)
        payload = make_payload(30, 1700000100)
        assert await store1.save(payload) is True
        parts_first = len(tg.messages)
        assert parts_first > 1  # payload не влез в одно сообщение — нарезался

        # Тот же payload второй раз — no-op по хэшу, сообщений не плодим.
        assert await store1.save(payload) is False
        assert len(tg.messages) == parts_first

        # «Рестарт»: новый инстанс читает тот же Telegram и собирает payload.
        store2 = main.TelegramSnapshotStore(tg, chunk_size=200)
        loaded = await store2.load()
        assert loaded is not None
        assert loaded["events"] == payload["events"]
        assert loaded["cursors"] == payload["cursors"]

        # Повреждённая часть свежего снепшота — load возвращает None
        # (warmup тогда восстановит из истории), а не мусор.
        tg.messages[-1].raw_text = "битая часть"
        tg.messages[-1].text = "битая часть"
        store3 = main.TelegramSnapshotStore(tg, chunk_size=200)
        assert await store3.load() is None

        # Новый снапшот поверх: старый набор удалён, остался только новый.
        payload2 = make_payload(5, 1700000200)
        assert await store1.save(payload2, force=True) is True
        assert tg.deleted  # старые части приказали удалить
        assert all(m.raw_text.startswith("TCKBOTSNAP:v1:1700000200:") for m in tg.messages)
        store4 = main.TelegramSnapshotStore(tg, chunk_size=200)
        loaded2 = await store4.load()
        assert loaded2 is not None and len(loaded2["events"]) == 5

    asyncio.run(run())


def test_webapp_auth_and_api():
    token = webapp_auth.sign_map_token(2002, "secret-token", ttl_seconds=600, now=1000)
    assert webapp_auth.verify_map_token(token, "secret-token", now=1100) == 2002
    assert webapp_auth.verify_map_token(token, "secret-token", now=2000) is None
    assert webapp_auth.verify_map_token("bad.token.sig", "secret-token", now=1100) is None
    signed_route_url = webapp_auth.append_map_token("https://example.test/", 2002, "secret-token", {"route": "1"})
    assert "token=" in signed_route_url and "route=1" in signed_route_url

    init_data = _make_telegram_init_data(2002, "secret-token")
    assert webapp_auth.verify_telegram_init_data(init_data, "secret-token") == 2002
    assert webapp_auth.verify_telegram_init_data(init_data + "x", "secret-token") is None

    orig_req_auth = config.REQUIRE_WEBAPP_AUTH
    orig_bot_token = config.BOT_TOKEN
    orig_osrm = routing._osrm
    orig_osrm_points = routing._osrm_points
    orig_ors = routing._ors_avoid_route
    try:
        config.REQUIRE_WEBAPP_AUTH = True
        config.BOT_TOKEN = "secret-token"

        async def fake_osrm(http, o, d, alternatives=False):
            return [routing.Route(3200, 420, [[o[1], o[0]], [d[1], d[0]]])]

        async def fake_osrm_points(http, pts, alternatives=False):
            return [routing.Route(3400, 440, [[p[1], p[0]] for p in pts])]

        async def fake_ors(http, o, d, events, radius_m, hits=None, baseline_coords=None):
            return None

        routing._osrm = fake_osrm
        routing._osrm_points = fake_osrm_points
        routing._ors_avoid_route = fake_ors

        class FakeAssetHttp:
            async def get(self, url, **kwargs):
                if url.endswith("leaflet.css"):
                    return SimpleNamespace(status_code=200, content=b".leaflet-container{}")
                if url.endswith("leaflet.js") or url.endswith("leaflet.min.js"):
                    return SimpleNamespace(status_code=200, content=b"window.L={};")
                if url.endswith(".png"):
                    return SimpleNamespace(status_code=200, content=b"\x89PNG\r\n\x1a\n")
                return SimpleNamespace(status_code=404, content=b"")

        class FakeWebBot:
            def __init__(self):
                self.messages = []

            async def send_chat_action(self, chat_id, action):
                return True

            async def send_message(self, chat_id, text, **kwargs):
                self.messages.append((chat_id, text, kwargs))
                return SimpleNamespace(message_id=501)

            async def send_photo(self, chat_id, photo, caption=None, **kwargs):
                self.messages.append((chat_id, caption or "", kwargs))
                return SimpleNamespace(message_id=502)

        async def run_api_tests():
            store = Store(60, checkpoint_ttl_minutes=90)
            now = time.time()
            store.add(Event(now - 60, 46.48, 30.72, "Дерибасівська", "van"), now)
            stats = {"require_telethon": True, "telethon_connected": False}
            main._asset_cache.clear()
            web_bot = FakeWebBot()
            last_route_requests = {}
            app = main.create_web_app(
                store,
                http=FakeAssetHttp(),
                cache=GeocodeMemoryCache(),
                runtime_stats=stats,
                bot=web_bot,
                user_origins={},
                known_users={2002},
                last_route_requests=last_route_requests,
            )
            async with TestClient(TestServer(app)) as client:
                r_health_down = await client.get("/health")
                assert r_health_down.status == 503
                stats["telethon_connected"] = True
                r_health_up = await client.get("/health")
                assert r_health_up.status == 200

                r_unauth = await client.get("/api/events")
                assert r_unauth.status == 401
                r_map_unauth = await client.get("/map")
                assert r_map_unauth.status == 401

                signed = webapp_auth.sign_map_token(2002, "secret-token")
                r_map_ok = await client.get(f"/map?token={signed}")
                assert r_map_ok.status == 200
                html_text = await r_map_ok.text()
                assert "/assets/leaflet.js" in html_text and "Дерибасівська" in html_text
                # Подписи отметок при приближении (zoom >= 15) и фикс правого нижнего угла.
                assert "bindTooltip" in html_text and "labels-visible" in html_text and "ev-label" in html_text
                assert ".leaflet-bottom.leaflet-right" in html_text and "z-index: 1100" in html_text
                if shutil.which("node"):
                    scripts = re.findall(r"<script>(.*?)</script>", html_text, flags=re.S)
                    assert scripts
                    chk = subprocess.run(["node", "--check"], input=scripts[-1], text=True, capture_output=True)
                    assert chk.returncode == 0, chk.stderr

                r_api_ok = await client.get("/api/events", headers={"X-Telegram-Init-Data": init_data})
                assert r_api_ok.status == 200
                ev_data = await r_api_ok.json()
                assert len(ev_data["events"]) == 1

                r_route = await client.post(
                    "/api/route",
                    headers={"X-Telegram-Init-Data": init_data},
                    json={"origin": {"lat": 46.48, "lon": 30.70}, "destination": {"lat": 46.48, "lon": 30.74}, "radius_m": 350},
                )
                assert r_route.status == 200
                rt_json = await r_route.json()
                assert rt_json["detoured"] is True and rt_json["distance_m"] == 3400 and "google_url" in rt_json and "waze_url" in rt_json

                r_need_orig = await client.post(
                    "/api/route",
                    headers={"X-Telegram-Init-Data": init_data},
                    json={"dest_lat": 46.48, "dest_lon": 30.74, "init_data": init_data},
                )
                assert r_need_orig.status == 200 and (await r_need_orig.json()).get("need_origin") is True

                r_to_chat = await client.post(
                    "/api/route",
                    headers={"X-Telegram-Init-Data": init_data},
                    json={"dest_lat": 46.48, "dest_lon": 30.74, "origin_lat": 46.48, "origin_lon": 30.70, "init_data": init_data},
                )
                assert r_to_chat.status == 200 and (await r_to_chat.json()).get("ok") is True
                assert any(chat_id == 2002 and ("На пути" in txt or "Объезд" in txt) for chat_id, txt, _ in web_bot.messages)
                route_snapshot = last_route_requests[2002]["route_view"]
                assert len(route_snapshot["route_coords"]) >= 2

                # Кнопка под маршрутной мини-картой ведёт на /map?route=1:
                # страница получает снимок построенного маршрута и рисует его.
                r_route_map = await client.get(f"/map?token={signed}&route=1")
                assert r_route_map.status == 200
                route_html = await r_route_map.text()
                assert "renderRouteResult" in route_html and "applyInitialRoute" in route_html
                match = re.search(r"const INITIAL_DATA = (.*?);\n", route_html)
                assert match
                initial_data = json.loads(match.group(1))
                assert initial_data["route"]["route_coords"] == route_snapshot["route_coords"]
                assert initial_data["route"]["dest_label"]
                r_plain_map = await client.get(f"/map?token={signed}")
                plain_html = await r_plain_map.text()
                plain_match = re.search(r"const INITIAL_DATA = (.*?);\n", plain_html)
                assert plain_match and "route" not in json.loads(plain_match.group(1))

                r_js = await client.get("/assets/leaflet.js")
                assert r_js.status == 200
                r_tile = await client.get("/tiles/12/2397/1442.png")
                assert r_tile.status == 200

        asyncio.run(run_api_tests())
    finally:
        main._asset_cache.clear()
        config.REQUIRE_WEBAPP_AUTH = orig_req_auth
        config.BOT_TOKEN = orig_bot_token
        routing._osrm = orig_osrm
        routing._osrm_points = orig_osrm_points
        routing._ors_avoid_route = orig_ors


def test_bot_commands_and_modes():
    orig_geocode = bot.geocode_detailed
    orig_normalize = bot.normalize_place
    orig_extract_pts = bot.extract_route_points
    orig_build_route = bot.build_route
    orig_render = bot.render_route_map
    orig_admin_id = bot.config.ALLOWED_USER_ID
    orig_restrict = bot.config.RESTRICT_TO_ALLOWED_USER
    try:
        bot.config.ALLOWED_USER_ID = 777
        bot.config.RESTRICT_TO_ALLOWED_USER = False
        dp = Dispatcher(storage=MemoryStorage())
        dp.include_router(bot.router)
        assert "my_chat_member" in dp.resolve_used_update_types()

        tg_bot = FakeTelegramBot()
        bot._NOTIFIED_NEW_USERS.clear()
        user_origins = {}
        known_users = set()
        user_places = {}
        user_radii = {}
        last_route_requests = {}
        active_route_watches = {}

        m_help = FakeMessage("/start", user_id=2002, chat_id=2002, username="alex", first_name="Алекс", tg_bot=tg_bot)
        asyncio.run(bot.on_help(m_help, user_origins, known_users))
        assert "Преображенская 24 на Аркадию" in m_help.answers[0][0]
        assert m_help.answers[0][1].get("parse_mode") == "HTML"
        assert m_help.answers[0][1].get("reply_markup") == bot.MAIN_KEYBOARD
        assert 2002 in known_users
        assert len(tg_bot.sent_messages) == 1 and tg_bot.sent_messages[0][0] == 777
        assert "Новый пользователь" in tg_bot.sent_messages[0][1]
        assert "начал пользоваться ботом" not in tg_bot.sent_messages[0][1]

        store = Store(60, checkpoint_ttl_minutes=90)
        m_ev_empty = FakeMessage("/events", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_events(m_ev_empty, store, user_origins, known_users))
        assert "Активных отметок нет" in m_ev_empty.answers[0][0]

        now = time.time()
        store.add(Event(now - 120, 46.445, 30.745, "Сегедская", "van"), now)
        store.add(Event(now - 3000, 46.455, 30.750, "10 Апреля", "checkpoint"), now)
        m_ev = FakeMessage("/events", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_events(m_ev, store, user_origins, known_users))
        assert "микроавтобус (ТЦК)" in m_ev.answers[0][0] and "блокпост" in m_ev.answers[0][0]

        m_loc_u1 = FakeMessage(location=SimpleNamespace(latitude=46.4835, longitude=30.7315), user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_location(m_loc_u1, user_origins, known_users))
        m_loc_live = FakeMessage(location=SimpleNamespace(latitude=46.4840, longitude=30.7320), user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_live_location_update(m_loc_live, user_origins))
        assert user_origins[2002] == (46.4840, 30.7320)

        m_loc_u2 = FakeMessage(location=SimpleNamespace(latitude=46.4800, longitude=30.7100), user_id=3003, chat_id=3003, username="olga", first_name="Ольга", tg_bot=tg_bot)
        asyncio.run(bot.on_location(m_loc_u2, user_origins, known_users))
        assert user_origins[3003] == (46.4800, 30.7100)

        async def fake_geocode_detailed(http, place, cache, storage=None):
            p = place.lower()
            if "преображен" in p:
                return (46.4835, 30.7315, "вулиця Преображенська, 24"), ""
            if "шевченк" in p or "парк" in p or "park" in p:
                return (46.4750, 30.7520, "Парк Шевченка"), ""
            return None, "Nominatim: HTTP 429; Photon: пусто"

        async def fake_normalize(place, http=None, storage=None):
            return "Shevchenko Park" if "сквер" in place.lower() else ""

        async def fake_extract_pts(text, http=None, storage=None):
            if "свободный запрос" in text:
                return ("Преображенская, 24", "Парк Шевченко")
            return None

        async def fake_build_clean(http, origin, dest, events, radius_m=None):
            return routing.Result(
                routing.Route(4500, 540, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                routing.Route(4500, 540, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                [],
                [],
                False,
            )

        async def fake_render_ok(http, origin, dest, res, events, radius_m):
            return b"\x89PNG\r\n\x1a\nfake"

        bot.geocode_detailed = fake_geocode_detailed
        bot.normalize_place = fake_normalize
        bot.extract_route_points = fake_extract_pts
        bot.build_route = fake_build_clean
        bot.render_route_map = fake_render_ok

        m_home_set = FakeMessage("/home Преображенская 24", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_home_command(m_home_set, store, None, {}, user_origins, known_users, user_places=user_places))
        assert "home" in user_places[2002]
        m_work_set = FakeMessage("/work Парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_work_command(m_work_set, store, None, {}, user_origins, known_users, user_places=user_places))
        assert "work" in user_places[2002]

        m_home_work = FakeMessage("дом -> работа", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(
            bot.on_text(
                m_home_work,
                store,
                None,
                {},
                user_origins,
                known_users,
                user_places=user_places,
                user_radii=user_radii,
                last_route_requests=last_route_requests,
                active_route_watches=active_route_watches,
            )
        )
        assert len(m_home_work.photos) == 1 and 2002 in last_route_requests

        m_pair = FakeMessage("ул. Преображенская, 24 на парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_pair, store, None, {}, user_origins, known_users))
        assert len(m_pair.photos) == 1
        assert "На пути отметок нет" in m_pair.photos[0][1]
        assert m_pair.bot.actions[-3:] == [(2002, "typing"), (2002, "typing"), (2002, "upload_photo")]
        assert m_pair.status_messages[0].deleted is True

        m_free = FakeMessage("свободный запрос", user_id=4004, chat_id=4004, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_free, store, None, {}, user_origins, known_users))
        assert len(m_free.photos) == 1

        m_no_origin = FakeMessage("неизвестно что", user_id=5005, chat_id=5005, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_no_origin, store, None, {}, user_origins, known_users))
        assert "Моя геопозиция" in m_no_origin.answers[-1][0]

        m_with_origin = FakeMessage("сквер", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_with_origin, store, None, {}, user_origins, known_users))
        assert len(m_with_origin.photos) == 1

        m_missing = FakeMessage("куда-то туда -> никуда", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_missing, store, None, {}, user_origins, known_users))
        assert "Не нашёл:" in m_missing.answers[-1][0]

        async def fake_build_err(http, origin, dest, events, radius_m=None):
            raise routing.RouteError("Маршрут не найден.")

        bot.build_route = fake_build_err
        m_err = FakeMessage("Преображенская, 24 -> парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_err, store, None, {}, user_origins, known_users))
        assert m_err.answers[-1][0] == "Маршрут не найден."

        async def fake_build_partial(http, origin, dest, events, radius_m=None):
            ev1 = Event(now - 60, 46.45164, 30.74338, "Сегедская", "van")
            ev2 = Event(now - 60, 46.48415, 30.74830, "Канатная", "van")
            return routing.Result(
                routing.Route(8100, 1080, [[origin[1], origin[0]], [30.758, 46.462], [dest[1], dest[0]]]),
                routing.Route(6600, 720, [[origin[1], origin[0]], [30.743, 46.452], [dest[1], dest[0]]]),
                [ev1, ev2],
                [ev2],
                True,
            )

        bot.build_route = fake_build_partial
        m_partial = FakeMessage("Преображенская, 24 -> парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_partial, store, None, {}, user_origins, known_users))
        assert len(m_partial.photos) == 1 and "Частичный объезд" in m_partial.photos[0][1]

        async def fake_build_long_detour(http, origin, dest, events, radius_m=None):
            big_hits = [Event(now - 60, 46.44, 30.74, f"Длинная улица имени {i}", "van") for i in range(25)]
            return routing.Result(
                routing.Route(5300, 660, [[origin[1], origin[0]], [30.735, 46.445], [dest[1], dest[0]]]),
                routing.Route(4500, 540, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                big_hits,
                [],
                True,
            )

        bot.build_route = fake_build_long_detour
        m_long = FakeMessage("Преображенская, 24 -> парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_long, store, None, {}, user_origins, known_users))
        assert len(m_long.photos) == 1 and len(m_long.answers) == 2

        bot.config.RESTRICT_TO_ALLOWED_USER = True
        m_denied = FakeMessage("/start", user_id=9999, chat_id=9999, tg_bot=tg_bot)
        asyncio.run(bot.on_help(m_denied, user_origins, known_users))
        assert len(m_denied.answers) == 0
        bot.config.RESTRICT_TO_ALLOWED_USER = False

        ev_ban = SimpleNamespace(
            chat=SimpleNamespace(type="private"),
            from_user=SimpleNamespace(id=2002, username="alex", first_name="Алекс", last_name="", full_name="Алекс"),
            old_chat_member=SimpleNamespace(status="member"),
            new_chat_member=SimpleNamespace(status="kicked"),
            bot=tg_bot,
        )
        _admin_msgs_before_ban = len(tg_bot.sent_messages)
        asyncio.run(bot.on_my_chat_member(ev_ban, user_origins, known_users))
        assert 2002 not in user_origins and 2002 not in known_users
        # Про блокировку/удаление админу тихо: никаких новых сообщений.
        assert len(tg_bot.sent_messages) == _admin_msgs_before_ban
        assert 2002 in bot._NOTIFIED_NEW_USERS

        # Вернувшийся после блокировки юзер снова known, но админу
        # как новый/возобновившийся не приходит — уже был.
        ev_back = SimpleNamespace(
            chat=SimpleNamespace(type="private"),
            from_user=SimpleNamespace(id=2002, username="alex", first_name="Алекс", last_name="", full_name="Алекс"),
            old_chat_member=SimpleNamespace(status="kicked"),
            new_chat_member=SimpleNamespace(status="member"),
            bot=tg_bot,
        )
        asyncio.run(bot.on_my_chat_member(ev_back, user_origins, known_users))
        assert 2002 in known_users
        assert len(tg_bot.sent_messages) == _admin_msgs_before_ban
    finally:
        bot.geocode_detailed = orig_geocode
        bot.normalize_place = orig_normalize
        bot.extract_route_points = orig_extract_pts
        bot.build_route = orig_build_route
        bot.render_route_map = orig_render
        bot.config.ALLOWED_USER_ID = orig_admin_id
        bot.config.RESTRICT_TO_ALLOWED_USER = orig_restrict
        bot.WAITING_SUPPORT_USERS.clear()


def test_bot_ui_and_menu():
    assert 0 < len(bot.BOT_DESCRIPTION) <= 512
    assert 0 < len(bot.BOT_SHORT_DESCRIPTION) <= 120
    assert len(bot.BOT_COMMANDS) == 9

    rows = bot.MAIN_KEYBOARD.keyboard
    assert len(rows) == 2
    assert [btn.text for btn in rows[0]] == [bot.BTN_LOCATION, bot.BTN_EVENTS]
    assert not rows[0][0].request_location  # часть клиентов игнорирует такую кнопку
    assert [btn.text for btn in rows[1]] == [bot.BTN_MAP, bot.BTN_HELP]
    assert bot.BTN_HELP not in (bot.BTN_HELP_LEGACY, bot.BTN_SUPPORT)
    admin_rows = bot.ADMIN_KEYBOARD.keyboard
    assert len(admin_rows) == 3
    assert [btn.text for btn in admin_rows[2]] == [bot.BTN_ACTIVE_USERS, bot.BTN_STATUS]

    class TagValidator(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []

        def handle_starttag(self, tag, attrs):
            self.stack.append(tag)

        def handle_endtag(self, tag):
            assert self.stack and self.stack[-1] == tag, (tag, self.stack)
            self.stack.pop()

    validator = TagValidator()
    validator.feed(bot.HELP)
    validator.close()
    assert not validator.stack

    class SetupBotStub:
        def __init__(self, fail_description=False):
            self.calls = []
            self.fail_description = fail_description

        async def set_my_commands(self, commands):
            self.calls.append(("commands", [c.command for c in commands]))

        async def set_chat_menu_button(self, menu_button):
            self.calls.append(("menu_button", type(menu_button)))

        async def set_my_description(self, description):
            if self.fail_description:
                raise TelegramAPIError(method=SendMessage(chat_id=1, text="x"), message="rate limit")
            self.calls.append(("description", description))

        async def set_my_short_description(self, short_description):
            self.calls.append(("short_description", short_description))

    ok_stub = SetupBotStub()
    asyncio.run(bot.setup_bot_ui(ok_stub))
    assert len(ok_stub.calls) == 4

    err_stub = SetupBotStub(fail_description=True)
    asyncio.run(bot.setup_bot_ui(err_stub))
    assert ("short_description", bot.BOT_SHORT_DESCRIPTION) in err_stub.calls

    async def verify_menu_buttons():
        sent = []
        msg_seq = 100

        class MockBot:
            id = 1

            async def __call__(self, method, request_timeout=None):
                nonlocal msg_seq
                msg_seq += 1
                sent.append(method)
                if isinstance(method, (AnswerCallbackQuery, DeleteMessage, EditMessageText)):
                    return True
                return Message(
                    message_id=msg_seq,
                    date=datetime.datetime.now(),
                    chat=Chat(id=method.chat_id, type="private"),
                    text=getattr(method, "text", "ok") or "ok",
                ).as_(self)

            async def send_message(self, chat_id, text, **kwargs):
                return await self(SendMessage(chat_id=chat_id, text=text, **kwargs))

            async def send_photo(self, chat_id, photo, caption=None, **kwargs):
                return await self(SendPhoto(chat_id=chat_id, photo=photo, caption=caption, **kwargs))

            async def send_chat_action(self, chat_id, action, **kwargs):
                return await self(SendChatAction(chat_id=chat_id, action=action, **kwargs))

            async def set_chat_menu_button(self, chat_id=None, menu_button=None, **kwargs):
                return await self(SetChatMenuButton(chat_id=chat_id, menu_button=menu_button))

        db = SQLiteStorage(":memory:")
        await db.init()
        store = Store(60, checkpoint_ttl_minutes=90)
        dp = Dispatcher(
            storage=MemoryStorage(),
            store=store,
            http=object(),
            cache=GeocodeMemoryCache(),
            user_origins={2002: (46.48, 30.72)},
            known_users={2002},
            user_places={},
            user_radii={},
            user_alerts={},
            last_route_requests={
                2002: {
                    "origin": (46.48, 30.70),
                    "dest": (46.48, 30.74),
                    "origin_label": "Старт",
                    "dest_label": "Финиш",
                }
            },
            active_route_watches={},
            runtime_stats={"telethon_connected": True, "warmup_done": True},
        )
        dp["storage"] = db
        prev_parent = bot.router.parent_router
        prev_admin_id = bot.config.ALLOWED_USER_ID
        prev_webapp_url = bot.config.WEBAPP_URL
        prev_token = bot.config.BOT_TOKEN
        orig_render_events = bot.render_events_map
        orig_build_route = bot.build_route
        orig_render_route = bot.render_route_map
        orig_geocode = bot.geocode_detailed
        orig_extract_pts = bot.extract_route_points

        bot.config.ALLOWED_USER_ID = 777
        bot.config.WEBAPP_URL = "https://example.onrender.com"
        bot.config.BOT_TOKEN = "123456:TESTTOKEN"
        bot.WAITING_SUPPORT_USERS.clear()
        bot.SUPPORT_REPLY_TARGETS.clear()
        bot.router._parent_router = None
        dp.include_router(bot.router)
        mock_bot = MockBot()

        async def fake_render_events(http, items, radius_m, city_center=None):
            return b"\xff\xd8\xff\xe0fake-events-jpg"

        async def fake_build_route(http, origin, dest, events, radius_m=None):
            return routing.Result(
                routing.Route(3500, 420, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                routing.Route(3500, 420, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                [],
                [],
                False,
            )

        async def fake_render_route(http, origin, dest, res, events, radius_m):
            return None

        async def fake_geocode(http, place, cache, storage=None):
            return (46.485, 30.735, "Дерибасівська"), ""

        async def fake_extract_pts(text, http=None, storage=None):
            return None

        bot.render_events_map = fake_render_events
        bot.build_route = fake_build_route
        bot.render_route_map = fake_render_route
        bot.geocode_detailed = fake_geocode
        bot.extract_route_points = fake_extract_pts
        try:
            cases = [
                (1, 2002, "Test", "/help"),
                (2, 2002, "Test", bot.BTN_SUPPORT),
                (3, 2002, "Test", "Не строится маршрут на Аркадию"),
                (4, 2002, "Test", "/alerts"),
                (5, 2002, "Test", bot.BTN_ACTIVE_USERS),
                (6, 777, "Admin", "/start"),
                (7, 777, "Admin", bot.BTN_ACTIVE_USERS),
                (8, 777, "Admin", bot.BTN_STATUS),
                (9, 777, "Admin", "/add checkpoint Дерибасовская"),
                (10, 777, "Admin", "/remove Дерибасовская"),
                (16, 2002, "Test", bot.BTN_LOCATION),
                # Свежий юзер без сохранённого старта: кнопка геопозиции,
                # затем адрес «откуда» одним сообщением, затем «куда».
                (17, 3003, "Test2", bot.BTN_LOCATION),
                (18, 3003, "Test2", "Преображенская 24"),
                (19, 3003, "Test2", "Парк Шевченко"),
                (20, 2002, "Test", bot.BTN_STATUS),
                (21, 2002, "Test", bot.BTN_MAP),
            ]
            for idx, uid, name, text in cases:
                upd = Update(
                    update_id=idx,
                    message=Message(
                        message_id=idx,
                        date=datetime.datetime.now(),
                        chat=Chat(id=uid, type="private"),
                        from_user=User(id=uid, is_bot=False, first_name=name),
                        text=text,
                    ),
                )
                await dp.feed_update(mock_bot, upd)

            # Выбрать новый старт при уже сохранённой геопозиции.
            assert dp["user_origins"][3003] == (46.485, 30.735)
            assert dp["last_route_requests"][3003]["used_saved_origin"]
            async def press(text):
                await dp.feed_update(mock_bot, Update(update_id=101, message=Message(
                    message_id=101, date=datetime.datetime.now(), chat=Chat(id=3003,type="private"),
                    from_user=User(id=3003,is_bot=False,first_name="Test2"), text=text)))
            async def new_start(*args, **kwargs):
                return (46.49, 30.71, "Новый старт"), ""
            bot.geocode_detailed = new_start
            await press(bot.BTN_LOCATION)
            await press("Новый старт")
            assert dp["user_origins"][3003] == (46.49, 30.71)
            bot.geocode_detailed = fake_geocode
            await press("Финиш")
            assert dp["last_route_requests"][3003]["origin"] == (46.49, 30.71)
            assert dp["last_route_requests"][3003]["dest"] == (46.485, 30.735)
            await press("/repeat")
            assert dp["last_route_requests"][3003]["origin"] == (46.49, 30.71)

            cb_upd = Update(
                update_id=11,
                callback_query=CallbackQuery(
                    id="cb1",
                    from_user=User(id=2002, is_bot=False, first_name="Test"),
                    chat_instance="ci1",
                    data="route:rad:500",
                    message=Message(
                        message_id=200,
                        date=datetime.datetime.now(),
                        chat=Chat(id=2002, type="private"),
                        text="route",
                    ),
                ),
            )
            await dp.feed_update(mock_bot, cb_upd)

            now = time.time()
            store.add(Event(now - 75 * 60, 46.49, 30.73, "Блокпост 10 Апреля", "checkpoint"), now)
            store.add(Event(now - 20 * 60, 46.47, 30.71, "Сегедская", "van"), now)
            upd_events = Update(
                update_id=12,
                message=Message(
                    message_id=12,
                    date=datetime.datetime.now(),
                    chat=Chat(id=2002, type="private"),
                    from_user=User(id=2002, is_bot=False, first_name="Test"),
                    text=bot.BTN_EVENTS,
                ),
            )
            await dp.feed_update(mock_bot, upd_events)
            cb_rev = Update(
                update_id=13,
                callback_query=CallbackQuery(
                    id="cb2",
                    from_user=User(id=2002, is_bot=False, first_name="Test"),
                    chat_instance="ci1",
                    data="route:reverse",
                    message=Message(
                        message_id=201,
                        date=datetime.datetime.now(),
                        chat=Chat(id=2002, type="private"),
                        text="route",
                    ),
                ),
            )
            await dp.feed_update(mock_bot, cb_rev)

            cb_adm_reply = Update(
                update_id=14,
                callback_query=CallbackQuery(
                    id="cb3",
                    from_user=User(id=777, is_bot=False, first_name="Admin"),
                    chat_instance="ci1",
                    data="adm_reply:2002",
                    message=Message(
                        message_id=202,
                        date=datetime.datetime.now(),
                        chat=Chat(id=777, type="private"),
                        text="support msg",
                    ),
                ),
            )
            await dp.feed_update(mock_bot, cb_adm_reply)

            upd_adm_text = Update(
                update_id=15,
                message=Message(
                    message_id=15,
                    date=datetime.datetime.now(),
                    chat=Chat(id=777, type="private"),
                    from_user=User(id=777, is_bot=False, first_name="Admin"),
                    text="Уже починили, проверьте",
                ),
            )
            await dp.feed_update(mock_bot, upd_adm_text)
        finally:
            await db.close()
            bot.render_events_map = orig_render_events
            bot.build_route = orig_build_route
            bot.render_route_map = orig_render_route
            bot.geocode_detailed = orig_geocode
            bot.extract_route_points = orig_extract_pts
            bot.router._parent_router = prev_parent
            bot.config.ALLOWED_USER_ID = prev_admin_id
            bot.config.WEBAPP_URL = prev_webapp_url
            bot.config.BOT_TOKEN = prev_token
            bot.WAITING_SUPPORT_USERS.clear()
            bot.SUPPORT_REPLY_TARGETS.clear()
            bot.ADMIN_ACTIVE_REPLY_TARGET.clear()

        texts = [(getattr(m, "text", None) or getattr(m, "caption", None) or "") for m in sent]
        assert any("Навигатор объезда" in t for t in texts)
        assert any("Введите сообщение, оно отправится разработчику" in t for t in texts)
        assert any("📩 Сообщение в поддержку от пользователя:" in t for t in texts)
        assert any("Оповещения по маршруту" in t for t in texts)
        assert any("Эта кнопка доступна только администратору." in t for t in texts)
        assert sum(1 for t in texts if "Эта кнопка доступна только администратору." in t) >= 2
        assert any("Точка «откуда» запомнена" in t and "Теперь напишите, куда едете" in t for t in texts)
        assert any("Статус системы" in t for t in texts)
        assert any("Gemini" in t and "extract_batch" in t and "normalize_place" in t for t in texts)
        assert any("из них свежих <15м" in t for t in texts)
        assert any("Отметка добавлена" in t for t in texts)
        assert any("Удалено отметок рядом с точкой: 1" in t for t in texts)
        assert any("радиус 500м" in t for t in texts)
        assert any("📍 А: Финиш" in t and "🏁 Б: Старт" in t for t in texts)
        assert any("💬 Ответ разработчика:" in t and "Уже починили, проверьте" in t for t in texts)
        assert any("Интерактивная карта активных отметок" in t for t in texts)
        menu_btn_calls = [m for m in sent if isinstance(m, SetChatMenuButton)]
        assert menu_btn_calls, "expected per-user WebApp menu button to be installed"
        assert any(
            m.chat_id == 2002 and m.menu_button is not None and "token=" in m.menu_button.web_app.url
            for m in menu_btn_calls
        )
        send_photos = [m for m in sent if hasattr(m, "photo")]
        assert len(send_photos) == 1
        assert "token=" in send_photos[0].reply_markup.inline_keyboard[0][0].web_app.url
        route_web_urls = []
        for sent_msg in sent:
            markup = getattr(sent_msg, "reply_markup", None)
            if markup is None or not hasattr(markup, "inline_keyboard"):
                continue
            for row in markup.inline_keyboard:
                for button in row:
                    web_app = getattr(button, "web_app", None)
                    if web_app is not None:
                        route_web_urls.append(web_app.url)
        assert any("route=1" in url for url in route_web_urls)
        assert "route_view" in dp["last_route_requests"][2002]
        # Порядок в /events: сначала список отметок, потом карта.
        list_idx = next(i for i, m in enumerate(sent) if "ТЦК и патрули" in (getattr(m, "text", None) or "") or "Блокпосты (за" in (getattr(m, "text", None) or ""))
        photo_idx = next(i for i, m in enumerate(sent) if m is send_photos[0])
        assert list_idx < photo_idx
        assert any("скрепк" in t.lower() for t in texts)

    asyncio.run(verify_menu_buttons())


def test_new_ux_and_error_forwarding(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(bot, "normalize_place", AsyncMock(return_value=""))
    monkeypatch.setattr(bot, "extract_route_points", AsyncMock(return_value=None))
    assert geo.short_place_label("вулиця Преображенська, 24, Приморський район, Одеса, Одеська область, Україна") == "вулиця Преображенська, 24"

    class FakeRevHttp:
        async def get(self, url, params=None, headers=None, timeout=6):
            if "arcgis" in url:
                return SimpleNamespace(status_code=200, json=lambda: {"address": {"ShortLabel": "вул. Дерибасівська, 10"}})
            return SimpleNamespace(status_code=404, json=lambda: {})

    geo._reverse_cache.clear()
    rev_label = asyncio.run(geo.reverse_geocode(FakeRevHttp(), 46.4846, 30.7326))
    assert rev_label == "вул. Дерибасівська, 10"

    async def run_checks():
        sent = []
        seq = 200

        class MockBot:
            id = 1

            async def __call__(self, method, request_timeout=None):
                nonlocal seq
                seq += 1
                sent.append(method)
                if isinstance(method, (AnswerCallbackQuery, DeleteMessage, EditMessageText)):
                    return True
                return Message(
                    message_id=seq,
                    date=datetime.datetime.now(),
                    chat=Chat(id=getattr(method, "chat_id", 1), type="private"),
                    text=getattr(method, "text", "ok") or "ok",
                ).as_(self)

            async def send_message(self, chat_id, text, **kwargs):
                return await self(SendMessage(chat_id=chat_id, text=text, **kwargs))

            async def send_photo(self, chat_id, photo, caption=None, **kwargs):
                return await self(SendPhoto(chat_id=chat_id, photo=photo, caption=caption, **kwargs))

            async def send_chat_action(self, chat_id, action, **kwargs):
                return await self(SendChatAction(chat_id=chat_id, action=action, **kwargs))

        store = Store(60, checkpoint_ttl_minutes=90, groups_count=2)
        store.record_group_message(time.time() - 30)
        user_origins = {}
        known_users = {2002}
        last_route_requests = {}
        user_radii = {}
        active_route_watches = {}
        dp = Dispatcher(
            storage=MemoryStorage(),
            store=store,
            http=None,
            cache=GeocodeMemoryCache(),
            user_origins=user_origins,
            known_users=known_users,
            user_radii=user_radii,
            last_route_requests=last_route_requests,
            active_route_watches=active_route_watches,
        )
        prev_parent = bot.router.parent_router
        prev_admin = bot.config.ALLOWED_USER_ID
        prev_token = bot.config.BOT_TOKEN
        prev_restrict = bot.config.RESTRICT_TO_ALLOWED_USER
        prev_auth = bot.config.REQUIRE_WEBAPP_AUTH
        orig_geo = bot.geocode_detailed
        orig_build = bot.build_route
        orig_render = bot.render_route_map

        bot.config.ALLOWED_USER_ID = 777
        bot.config.BOT_TOKEN = "123456:test-secret-token"
        bot.config.RESTRICT_TO_ALLOWED_USER = False
        bot.config.REQUIRE_WEBAPP_AUTH = True
        bot.WAITING_SUPPORT_USERS.clear()
        bot.ADMIN_ACTIVE_REPLY_TARGET.clear()
        bot.USER_ORIGIN_META.clear()
        bot.router._parent_router = None
        dp.include_router(bot.router)
        mock_bot = MockBot()

        async def fake_geo(http, place, cache, storage=None):
            if "преображен" in place.lower():
                return (46.4835, 30.7315, "вул. Преображенська, 24"), ""
            if "аркад" in place.lower():
                return (46.4270, 30.7665, "Аркадія"), ""
            return None, "Nominatim: HTTP 429; Photon: пусто"

        build_calls = []

        async def fake_build(http, origin, dest, events, radius_m=None):
            build_calls.append((origin, dest))
            return routing.Result(
                routing.Route(4200, 480, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                routing.Route(4200, 480, [[origin[1], origin[0]], [dest[1], dest[0]]]),
                [],
                [],
                False,
            )

        async def fake_render(http, origin, dest, res, events, radius_m):
            return b"\xff\xd8\xff\xe0fake-route"

        bot.geocode_detailed = fake_geo
        bot.build_route = fake_build
        bot.render_route_map = fake_render

        try:
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=1,
                        date=datetime.datetime.now(),
                        chat=Chat(id=2002, type="private"),
                        from_user=User(id=2002, is_bot=False, first_name="Алекс"),
                        text=bot.BTN_SUPPORT,
                    ),
                ),
            )
            assert 2002 in bot.WAITING_SUPPORT_USERS

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=2,
                    callback_query=CallbackQuery(
                        id="cb1",
                        from_user=User(id=2002, is_bot=False, first_name="Алекс"),
                        chat_instance="ci1",
                        data="support:cancel",
                        message=Message(
                            message_id=201,
                            date=datetime.datetime.now(),
                            chat=Chat(id=2002, type="private"),
                            from_user=User(id=1, is_bot=True, first_name="Bot"),
                            text="Введите сообщение",
                        ),
                    ),
                ),
            )
            assert 2002 not in bot.WAITING_SUPPORT_USERS

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=3,
                    callback_query=CallbackQuery(
                        id="cb2",
                        from_user=User(id=777, is_bot=False, first_name="Admin"),
                        chat_instance="ci1",
                        data="adm_reply:2002",
                        message=Message(
                            message_id=202,
                            date=datetime.datetime.now(),
                            chat=Chat(id=777, type="private"),
                            from_user=User(id=1, is_bot=True, first_name="Bot"),
                            text="Сообщение",
                        ),
                    ),
                ),
            )
            assert bot.ADMIN_ACTIVE_REPLY_TARGET.get(777) == 2002

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=4,
                    message=Message(
                        message_id=4,
                        date=datetime.datetime.now(),
                        chat=Chat(id=777, type="private"),
                        from_user=User(id=777, is_bot=False, first_name="Admin"),
                        text="Ответ через кнопку",
                    ),
                ),
            )
            assert 777 not in bot.ADMIN_ACTIVE_REPLY_TARGET
            assert any(isinstance(m, SendMessage) and m.chat_id == 2002 and "Ответ через кнопку" in m.text for m in sent)

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=5,
                    message=Message(
                        message_id=5,
                        date=datetime.datetime.now(),
                        chat=Chat(id=2002, type="private"),
                        from_user=User(id=2002, is_bot=False, first_name="Алекс"),
                        text="Преображенская 24 -> Аркадия",
                    ),
                ),
            )
            route_photo = next(m for m in sent if isinstance(m, SendPhoto) and m.chat_id == 2002)
            assert route_photo.reply_markup.inline_keyboard[1][1].callback_data == "route:reverse"

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=6,
                    callback_query=CallbackQuery(
                        id="cb3",
                        from_user=User(id=2002, is_bot=False, first_name="Алекс"),
                        chat_instance="ci1",
                        data="route:reverse",
                        message=Message(
                            message_id=205,
                            date=datetime.datetime.now(),
                            chat=Chat(id=2002, type="private"),
                            from_user=User(id=1, is_bot=True, first_name="Bot"),
                            text="route",
                        ),
                    ),
                ),
            )
            assert len(build_calls) == 2
            assert build_calls[1] == (build_calls[0][1], build_calls[0][0])

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=7,
                    message=Message(
                        message_id=7,
                        date=datetime.datetime.now(),
                        chat=Chat(id=2002, type="private"),
                        from_user=User(id=2002, is_bot=False, first_name="Алекс"),
                        text="Куда-то туда -> никуда",
                    ),
                ),
            )
            assert any(isinstance(m, SendMessage) and m.chat_id == 777 and "Поиск адреса" in m.text and "Nominatim: HTTP 429" in m.text for m in sent)

            async def boom_build(http, origin, dest, events, radius_m=None):
                raise RuntimeError("unexpected routing crash")

            bot.build_route = boom_build
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=8,
                    message=Message(
                        message_id=8,
                        date=datetime.datetime.now(),
                        chat=Chat(id=2002, type="private"),
                        from_user=User(id=2002, is_bot=False, first_name="Алекс"),
                        text="Преображенская 24 -> Аркадия",
                    ),
                ),
            )
            assert any(isinstance(m, SendMessage) and m.chat_id == 777 and "Непредвиденное исключение" in m.text and "unexpected routing crash" in m.text for m in sent)
            assert any(isinstance(m, SendMessage) and m.chat_id == 2002 and "внутренняя ошибка" in m.text for m in sent)

            bot.build_route = fake_build
            app = main.create_web_app(
                store,
                http=None,
                cache=GeocodeMemoryCache(),
                bot=mock_bot,
                user_origins=user_origins,
                known_users=known_users,
                user_radii=user_radii,
                last_route_requests=last_route_requests,
                active_route_watches=active_route_watches,
            )
            auth_ts = str(int(time.time()))
            user_json = json.dumps({"id": 2002, "first_name": "Алекс", "username": "alex"}, ensure_ascii=False)
            raw_pairs = {"auth_date": auth_ts, "query_id": "Q1", "user": user_json}
            check_str = "\n".join(f"{k}={v}" for k, v in sorted(raw_pairs.items()))
            secret = hmac.new(b"WebAppData", bot.config.BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
            raw_pairs["hash"] = hmac.new(secret, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
            init_data = urlencode(raw_pairs)

            async with TestClient(TestServer(app)) as client:
                r_bad = await client.post("/api/route", json={"dest_lat": 46.4270, "dest_lon": 30.7665, "init_data": "bad"})
                assert r_bad.status == 403

                r_need = await client.post("/api/route", json={"dest_lat": 46.4270, "dest_lon": 30.7665, "init_data": init_data})
                assert r_need.status == 200
                assert (await r_need.json()).get("need_origin") is True

                r_ok = await client.post(
                    "/api/route",
                    json={"dest_lat": 46.4270, "dest_lon": 30.7665, "origin_lat": 46.4835, "origin_lon": 30.7315, "init_data": init_data},
                )
                assert r_ok.status == 200
                assert (await r_ok.json()).get("ok") is True
                assert 2002 in user_origins

                r_map = await client.get("/map", headers={"X-Telegram-Init-Data": init_data})
                assert r_map.status == 200
                html_text = await r_map.text()
                assert "routeGoChatBtn" in html_text and "locateBtn" in html_text
                if shutil.which("node"):
                    scripts = re.findall(r"<script>(.*?)</script>", html_text, flags=re.S)
                    assert scripts
                    chk = subprocess.run(["node", "--check"], input=scripts[-1], text=True, capture_output=True)
                    assert chk.returncode == 0, chk.stderr
        finally:
            bot.geocode_detailed = orig_geo
            bot.build_route = orig_build
            bot.render_route_map = orig_render
            bot.config.ALLOWED_USER_ID = prev_admin
            bot.config.BOT_TOKEN = prev_token
            bot.config.RESTRICT_TO_ALLOWED_USER = prev_restrict
            bot.config.REQUIRE_WEBAPP_AUTH = prev_auth
            bot.WAITING_SUPPORT_USERS.clear()
            bot.ADMIN_ACTIVE_REPLY_TARGET.clear()
            bot.USER_ORIGIN_META.clear()
            bot.router._parent_router = prev_parent

    asyncio.run(run_checks())
