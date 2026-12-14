import asyncio
import datetime
import io
import re
import shutil
import subprocess
import time
from html.parser import HTMLParser
from types import SimpleNamespace

from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.methods import SendChatAction, SendMessage
from aiogram.types import Chat, MenuButtonCommands, Message, Update, User
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import bot
import extract
import geo
import main
import map_render
import routing
from geo import circle_ring, haversine_m, min_dist_to_polyline_m, sample_points
from store import Event, Store


class FakeTelegramBot:
    def __init__(self, fail_user_action=False):
        self.actions = []
        self.sent_messages = []
        self.fail_user_action = fail_user_action

    async def send_chat_action(self, chat_id, action):
        if self.fail_user_action:
            raise TelegramForbiddenError(method=SendMessage(chat_id=chat_id, text="x"), message="Forbidden: bot was blocked by the user")
        self.actions.append((chat_id, action))

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))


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
        self.fail_answer = fail_answer

    async def answer(self, text, **kwargs):
        if self.fail_answer:
            raise TelegramForbiddenError(method=SendMessage(chat_id=self.chat.id, text=text), message="Forbidden: bot was blocked by the user")
        self.answers.append((text, kwargs))
        st = FakeStatusMessage(self.answers, len(self.answers) - 1)
        self.status_messages.append(st)
        return st

    async def answer_photo(self, photo, caption=None, **kwargs):
        if self.fail_answer:
            raise TelegramForbiddenError(method=SendMessage(chat_id=self.chat.id, text=caption or ""), message="Forbidden: bot was blocked by the user")
        self.photos.append((photo, caption, kwargs))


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

        async def get(self, url, params=None, headers=None, timeout=15):
            if "nominatim" in url:
                self.nom_calls += 1
                q = params["q"]
                if "пелиас" in q or "аркгис" in q or "фолбэк" in q or "ошибка629" in q:
                    return FakeResp(629, [])
                if "далеко" in q:
                    return FakeResp(200, [{"lat": "50.45", "lon": "30.52", "display_name": "Київ"}])
                return FakeResp(200, [{"lat": "46.48", "lon": "30.73", "display_name": "вулиця Преображенська, Одеса"}])
            if "pelias" in url:
                q = params["text"]
                if "пелиас" in q:
                    return FakeResp(200, {"features": [
                        {"geometry": {"coordinates": [30.72, 46.46]}, "properties": {"layer": "locality", "label": "Odesa"}},
                        {"geometry": {"coordinates": [30.71, 46.45]}, "properties": {"layer": "venue", "label": "Чужой объект"}},
                        {"geometry": {"coordinates": [30.7665, 46.4270]}, "properties": {"layer": "venue", "label": "Пляж пелиас Аркадия"}},
                    ]})
                return FakeResp(200, {"features": [{"geometry": {"coordinates": [30.72, 46.46]}, "properties": {"layer": "locality", "label": "Odesa"}}]})
            if "arcgis" in url:
                q = params["SingleLine"]
                if "аркгис" in q:
                    return FakeResp(200, {"candidates": [
                        {"score": 73, "attributes": {"Addr_type": "Locality"}, "location": {"x": 30.70, "y": 46.47}, "address": "Одеса"},
                        {"score": 91.5, "attributes": {"Addr_type": "PointAddress"}, "location": {"x": 30.7433, "y": 46.4516}, "address": "Аркгис Сегедська, 6"},
                    ]})
                return FakeResp(200, {"candidates": [{"score": 73, "attributes": {"Addr_type": "Locality"}, "location": {"x": 30.70, "y": 46.47}, "address": "Одеса"}]})
            q = params["q"]
            if "фолбэк" in q:
                return FakeResp(200, {"features": [{"geometry": {"coordinates": [30.7608, 46.4318]}, "properties": {"name": "Фолбэк Аркадія", "city": "Одеса"}}]})
            if "ошибка629" in q:
                return FakeResp(200, {"features": []})
            return FakeResp(503, {})

    orig_sleep = asyncio.sleep
    orig_key = geo.config.ORS_API_KEY
    try:
        async def fast_sleep(_sec):
            return None

        asyncio.sleep = fast_sleep
        geo.config.ORS_API_KEY = "test-key"
        geo._nominatim_blocked_until = 0.0
        geo._last_nominatim_ts = 0.0
        http = FakeHttp()
        cache = {}
        assert asyncio.run(geo.geocode(http, "", cache)) is None
        res1 = asyncio.run(geo.geocode(http, "Преображенская улица", cache))
        assert res1 is not None and abs(res1[0] - 46.48) < 0.001
        res2 = asyncio.run(geo.geocode(http, "Преображенская улица", cache))
        assert res2 == res1 and http.nom_calls == 1

        res_pelias, err_pelias = asyncio.run(geo.geocode_detailed(http, "пелиас", cache))
        assert res_pelias is not None and abs(res_pelias[0] - 46.4270) < 0.001 and err_pelias == ""

        geo._nominatim_blocked_until = 0.0
        res_arc, err_arc = asyncio.run(geo.geocode_detailed(http, "аркгис", cache))
        assert res_arc is not None and abs(res_arc[0] - 46.4516) < 0.001 and err_arc == ""

        res_fb, err_fb = asyncio.run(geo.geocode_detailed(http, "фолбэк", cache))
        assert res_fb is not None and abs(res_fb[0] - 46.4318) < 0.001 and err_fb == ""

        res_err, reason = asyncio.run(geo.geocode_detailed(http, "ошибка629", cache))
        assert res_err is None and "Nominatim: HTTP 629" in reason and "Pelias:" in reason and "ArcGIS:" in reason and "Photon: пусто" in reason
    finally:
        asyncio.sleep = orig_sleep
        geo.config.ORS_API_KEY = orig_key
        geo._nominatim_blocked_until = 0.0
        geo._last_nominatim_ts = 0.0


def test_store():
    s = Store(60)
    now = time.time()
    assert s.add(Event(now - 60, 46.48, 30.72, "A", "van"), now)
    assert not s.add(Event(now, 46.4801, 30.7201, "A2", "van"), now)
    assert not s.add(Event(now - 4000, 46.5, 30.7, "old", "van"), now)
    assert len(s.active(now)) == 1
    assert s.remove_near(46.4802, 30.7202, 300) == 1 and not s.active(now)
    s.add(Event(now - 3000, 46.48, 30.72, "A", "van"), now)
    assert not s.active(now + 1000)

    s_cp = Store(60, checkpoint_ttl_minutes=90)
    assert not s_cp.add(Event(now - 70 * 60, 46.48, 30.72, "OldVan", "van"), now)
    assert s_cp.add(Event(now - 75 * 60, 46.49, 30.73, "Checkpoint75", "checkpoint"), now)
    assert s_cp.add(Event(now - 20 * 60, 46.47, 30.71, "FreshVan", "van"), now)
    assert len(s_cp.active(now)) == 1 and s_cp.active(now)[0].place == "FreshVan"
    assert len(s_cp.active_overview(now)) == 2
    assert not s_cp.add(Event(now - 95 * 60, 46.46, 30.70, "OldCheckpoint", "checkpoint"), now)


def test_extract_all():
    raw = '```json\n{"events":[{"place":"Привоз","place_normalized":"Привоз, Одеса","kind":"VAN?","status":"cleared","minutes_ago":"15"},{"foo":1}]}\n```'
    ev = extract.clean(extract._loads(raw))
    assert len(ev) == 1 and ev[0]["kind"] == "van" and ev[0]["status"] == "cleared" and ev[0]["minutes_ago"] == 15
    assert extract.clean(extract._loads("мусор")) == []

    orig_client = extract._get_client
    try:
        class FakeResp:
            def __init__(self, text_out, fail=False):
                self._text = text_out
                self._fail = fail

            def raise_for_status(self):
                if self._fail:
                    raise RuntimeError("http error")

            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": self._text}]}}]}

        class FakeClient:
            def __init__(self, resp):
                self._resp = resp

            async def post(self, url, params=None, json=None):
                return self._resp

        extract._get_client = lambda: FakeClient(FakeResp('{"events":[{"place":"Аркадія","kind":"checkpoint","status":"active","minutes_ago":5}]}'))
        items = asyncio.run(extract.extract("Блокпост Аркадия 5 минут назад"))
        assert len(items) == 1 and items[0]["kind"] == "checkpoint"

        extract._get_client = lambda: FakeClient(FakeResp("вул. Преображенська, 24"))
        assert asyncio.run(extract.normalize_place("преображенка 24")) == "вул. Преображенська, 24"

        extract._get_client = lambda: FakeClient(FakeResp('{"origin":"Преображенська, 24","destination":"Парк Шевченка"}'))
        assert asyncio.run(extract.extract_route_points("от центра к парку")) == ("Преображенська, 24", "Парк Шевченка")

        extract._get_client = lambda: FakeClient(FakeResp("", fail=True))
        assert asyncio.run(extract.extract("тест")) == []
        assert asyncio.run(extract.normalize_place("тест")) == ""
        assert asyncio.run(extract.extract_route_points("тест")) is None
    finally:
        extract._get_client = orig_client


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
    orig_osrm = routing._osrm
    orig_osrm_points = routing._osrm_points
    orig_ors = routing._ors_avoid_route
    try:
        async def fake_osrm_with_alt(http, o, d, alternatives=False):
            if not alternatives:
                return [routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])]
            return [
                routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]]),
                routing.Route(6200, 720, [[30.70, 46.48], [30.72, 46.49], [30.74, 46.48]]),
            ]

        async def fake_ors_none(http, o, d, events, radius_m, hits=None):
            return None

        routing._osrm = fake_osrm_with_alt
        routing._ors_avoid_route = fake_ors_none
        now = time.time()
        on_route = Event(now, 46.48, 30.72, "X", "van")
        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert res.detoured and res.hits == [on_route] and not res.still

        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [], 350))
        assert not res.detoured and not res.hits

        async def fake_osrm_only_bad(http, o, d, alternatives=False):
            return [routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])]

        async def fake_ors_clean(http, o, d, events, radius_m, hits=None):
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


def test_map_render():
    orig_fetch = map_render._fetch_tile
    try:
        async def fake_tile(http, z, x, y):
            return Image.new("RGBA", (256, 256), (235, 240, 245, 255))

        map_render._fetch_tile = fake_tile
        now = time.time()
        events = [
            Event(now - 300, 46.445, 30.745, "ул. Дерибасовская", "van"),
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

        ev_map_bytes = asyncio.run(map_render.render_events_map(object(), events, 350, city_center=(46.4825, 30.7233)))
        assert ev_map_bytes is not None and ev_map_bytes.startswith(b"\xff\xd8\xff")
        ev_img = Image.open(io.BytesIO(ev_map_bytes))
        assert ev_img.size == (map_render.MAP_WIDTH, map_render.MAP_HEIGHT)
        assert asyncio.run(map_render.render_events_map(object(), [], 350)) is None
        assert asyncio.run(map_render.render_events_map(None, events, 350)) is None

        overview_pool = [
            Event(now - 60, 46.4825, 30.7233, "Одеса", "checkpoint"),
            Event(now - 120, 46.445, 30.745, "вулиця Сегедська, Одеса", "van"),
            Event(now - 180, 46.4451, 30.7451, "Сегедська 2, Одеса", "van"),
            Event(now - 240, 46.455, 30.750, "Французький бульвар, Одеса", "checkpoint"),
            Event(now - 300, 46.622, 31.100, "вулиця Новобілярська, Южне", "patrol"),
        ]
        deduped, focus = map_render._prepare_overview_events(overview_pool, (46.4825, 30.7233))
        assert all(ev.place != "Одеса" for ev in deduped)
        assert len(deduped) == 3
        assert len(focus) == 2

        async def fail_tile(http, z, x, y):
            return None

        map_render._fetch_tile = fail_tile
        assert asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350)) is None
    finally:
        map_render._fetch_tile = orig_fetch


def test_warmup_history():
    orig_extract = main.extract
    orig_geocode = main.geocode
    try:
        now = time.time()

        class FakeMsg:
            def __init__(self, ts, text):
                self.date = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
                self.raw_text = text

        class FakeTg:
            async def iter_messages(self, chat_id, limit=80):
                if chat_id == 999:
                    raise RuntimeError("chat unavailable")
                yield FakeMsg(now - 120, "Блокпост Аркадия")
                yield FakeMsg(now - 300, "Сегедская чисто уехали")
                yield FakeMsg(now - 600, "Сегедская бусик")
                yield FakeMsg(now - 5000, "Слишком старое сообщение")

        async def fake_extract(text):
            if "Аркадия" in text:
                return [{"place": "Аркадия", "place_normalized": "Аркадія, Одеса", "kind": "checkpoint", "status": "active", "minutes_ago": 0}]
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
            return None

        main.extract = fake_extract
        main.geocode = fake_geocode
        store = Store(60)
        sem = asyncio.Semaphore(2)
        asyncio.run(main.warmup_history(FakeTg(), [100, 999], 60, store, None, {}, sem))
        active = store.active()
        assert len(active) == 1 and active[0].place == "Аркадія, Одеса"
    finally:
        main.extract = orig_extract
        main.geocode = orig_geocode


def test_bot_commands_and_modes():
    orig_geocode = bot.geocode_detailed
    orig_normalize = bot.normalize_place
    orig_extract_pts = bot.extract_route_points
    orig_build_route = bot.build_route
    orig_render = bot.render_route_map
    orig_admin_id = bot.config.ALLOWED_USER_ID
    try:
        bot.config.ALLOWED_USER_ID = 777
        dp = Dispatcher()
        dp.include_router(bot.router)
        assert "my_chat_member" in dp.resolve_used_update_types()

        tg_bot = FakeTelegramBot()
        user_origins = {}
        known_users = set()

        m_help = FakeMessage("/start", user_id=2002, chat_id=2002, username="alex", first_name="Алекс", tg_bot=tg_bot)
        asyncio.run(bot.on_help(m_help, user_origins, known_users))
        assert "Преображенская 24 на Аркадию" in m_help.answers[0][0]
        assert m_help.answers[0][1].get("parse_mode") == "HTML"
        assert m_help.answers[0][1].get("reply_markup") == bot.MAIN_KEYBOARD
        assert 2002 in known_users
        assert len(tg_bot.sent_messages) == 1 and tg_bot.sent_messages[0][0] == 777
        assert "начал пользоваться ботом" in tg_bot.sent_messages[0][1]

        store = Store(60)
        m_ev_empty = FakeMessage("/events", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_events(m_ev_empty, store, user_origins, known_users))
        assert m_ev_empty.answers[0][0] == "Активных отметок нет."
        assert len(tg_bot.sent_messages) == 1

        now = time.time()
        store.add(Event(now - 120, 46.445, 30.745, "Сегедская", "van"), now)
        store.add(Event(now - 3000, 46.455, 30.750, "10 Апреля", "checkpoint"), now)
        m_ev = FakeMessage("/events", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_events(m_ev, store, user_origins, known_users))
        assert "микроавтобус (ТЦК)" in m_ev.answers[0][0] and "блокпост" in m_ev.answers[0][0]

        m_loc_u1 = FakeMessage(location=SimpleNamespace(latitude=46.4835, longitude=30.7315), user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_location(m_loc_u1, user_origins, known_users))
        m_loc_u2 = FakeMessage(location=SimpleNamespace(latitude=46.4800, longitude=30.7100), user_id=3003, chat_id=3003, username="olga", first_name="Ольга", tg_bot=tg_bot)
        asyncio.run(bot.on_location(m_loc_u2, user_origins, known_users))
        assert user_origins[2002] == (46.4835, 30.7315)
        assert user_origins[3003] == (46.4800, 30.7100)
        assert len(tg_bot.sent_messages) == 2

        async def fake_geocode_detailed(http, place, cache):
            p = place.lower()
            if "преображен" in p:
                return (46.4835, 30.7315, "вулиця Преображенська, 24"), ""
            if "шевченк" in p or "парк" in p or "park" in p:
                return (46.4750, 30.7520, "Парк Шевченка"), ""
            return None, "Nominatim: HTTP 429; Photon: пусто"

        async def fake_normalize(place):
            return "Shevchenko Park" if "сквер" in place.lower() else ""

        async def fake_extract_pts(text):
            if "свободный запрос" in text:
                return ("Преображенская, 24", "Парк Шевченко")
            return None

        async def fake_build_clean(http, origin, dest, events):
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

        m_pair = FakeMessage("ул. Преображенская, 24 на парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_pair, store, None, {}, user_origins, known_users))
        assert len(m_pair.photos) == 1
        assert "Условно безопасный проезд" in m_pair.photos[0][1]
        assert m_pair.bot.actions == [(2002, "typing"), (2002, "typing"), (2002, "upload_photo")]
        assert "Ищу адреса" in m_pair.answers[0][0]
        assert m_pair.status_messages[0].edits == [
            "⏳ Подбираю безопасный объезд и рисую карту...",
            "📤 Отправляю карту...",
        ]
        assert m_pair.status_messages[0].deleted is True

        m_free = FakeMessage("свободный запрос", user_id=4004, chat_id=4004, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_free, store, None, {}, user_origins, known_users))
        assert len(m_free.photos) == 1

        m_no_origin = FakeMessage("неизвестно что", user_id=5005, chat_id=5005, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_no_origin, store, None, {}, user_origins, known_users))
        assert "Сначала пришли геопозицию" in m_no_origin.answers[-1][0]
        assert m_no_origin.status_messages[0].deleted is True

        m_with_origin = FakeMessage("сквер", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_with_origin, store, None, {}, user_origins, known_users))
        assert len(m_with_origin.photos) == 1

        m_missing = FakeMessage("куда-то туда -> никуда", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_missing, store, None, {}, user_origins, known_users))
        assert "Не нашёл:" in m_missing.answers[-1][0]
        assert "Nominatim: HTTP 429; Photon: пусто" in m_missing.answers[-1][0]
        assert m_missing.status_messages[0].deleted is True

        async def fake_build_err(http, origin, dest, events):
            raise routing.RouteError("Маршрут не найден.")

        bot.build_route = fake_build_err
        m_err = FakeMessage("Преображенская, 24 -> парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_err, store, None, {}, user_origins, known_users))
        assert m_err.answers[-1][0] == "Маршрут не найден."
        assert m_err.status_messages[0].deleted is True

        async def fake_build_partial(http, origin, dest, events):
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
        assert len(m_partial.photos) == 1
        assert "Частичный объезд" in m_partial.photos[0][1]

        async def fake_build_long_detour(http, origin, dest, events):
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
        assert "&waypoints=" in m_long.answers[-1][0]

        async def fake_render_none(http, origin, dest, res, events, radius_m):
            return None

        bot.render_route_map = fake_render_none
        m_no_img = FakeMessage("Преображенская, 24 -> парк Шевченко", user_id=2002, chat_id=2002, tg_bot=tg_bot)
        asyncio.run(bot.on_text(m_no_img, store, None, {}, user_origins, known_users))
        assert len(m_no_img.photos) == 0 and len(m_no_img.answers) == 2

        ev_ban = SimpleNamespace(
            chat=SimpleNamespace(type="private"),
            from_user=SimpleNamespace(id=2002, username="alex", first_name="Алекс", last_name="", full_name="Алекс"),
            old_chat_member=SimpleNamespace(status="member"),
            new_chat_member=SimpleNamespace(status="kicked"),
            bot=tg_bot,
        )
        asyncio.run(bot.on_my_chat_member(ev_ban, user_origins, known_users))
        assert 2002 not in user_origins and 2002 not in known_users
        assert "заблокировал бота" in tg_bot.sent_messages[-1][1]
        assert "Все данные пользователя удалены" in tg_bot.sent_messages[-1][1]

        ev_unban = SimpleNamespace(
            chat=SimpleNamespace(type="private"),
            from_user=SimpleNamespace(id=2002, username="alex", first_name="Алекс", last_name="", full_name="Алекс"),
            old_chat_member=SimpleNamespace(status="kicked"),
            new_chat_member=SimpleNamespace(status="member"),
            bot=tg_bot,
        )
        asyncio.run(bot.on_my_chat_member(ev_unban, user_origins, known_users))
        assert 2002 in known_users
        assert "начал/возобновил" in tg_bot.sent_messages[-1][1]

        blocked_bot = FakeTelegramBot(fail_user_action=True)
        m_blocked = FakeMessage("Преображенская, 24 -> парк Шевченко", user_id=3003, chat_id=3003, username="olga", first_name="Ольга", tg_bot=blocked_bot, fail_answer=True)
        asyncio.run(bot.on_text(m_blocked, store, None, {}, user_origins, known_users))
        assert 3003 not in user_origins and 3003 not in known_users
        assert "заблокировал бота" in blocked_bot.sent_messages[-1][1]
    finally:
        bot.geocode_detailed = orig_geocode
        bot.normalize_place = orig_normalize
        bot.extract_route_points = orig_extract_pts
        bot.build_route = orig_build_route
        bot.render_route_map = orig_render
        bot.config.ALLOWED_USER_ID = orig_admin_id


def test_bot_ui_and_menu():
    assert 0 < len(bot.BOT_DESCRIPTION) <= 512
    assert 0 < len(bot.BOT_SHORT_DESCRIPTION) <= 120
    assert len(bot.BOT_COMMANDS) == 3

    rows = bot.MAIN_KEYBOARD.keyboard
    assert len(rows) == 1
    assert [btn.text for btn in rows[0]] == [bot.BTN_EVENTS, bot.BTN_HELP]
    admin_rows = bot.ADMIN_KEYBOARD.keyboard
    assert len(admin_rows) == 2
    assert [btn.text for btn in admin_rows[1]] == [bot.BTN_ACTIVE_USERS]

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
    assert ok_stub.calls == [
        ("commands", ["start", "events", "help"]),
        ("menu_button", MenuButtonCommands),
        ("description", bot.BOT_DESCRIPTION),
        ("short_description", bot.BOT_SHORT_DESCRIPTION),
    ]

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
                return Message(
                    message_id=msg_seq,
                    date=datetime.datetime.now(),
                    chat=Chat(id=method.chat_id, type="private"),
                    text=getattr(method, "text", "ok") or "ok",
                )

            async def send_message(self, chat_id, text, **kwargs):
                return await self(SendMessage(chat_id=chat_id, text=text, **kwargs))

            async def send_chat_action(self, chat_id, action, **kwargs):
                return await self(SendChatAction(chat_id=chat_id, action=action, **kwargs))

        store = Store(60, checkpoint_ttl_minutes=90)
        dp = Dispatcher(store=store, http=object(), cache={}, user_origins={2002: (46.48, 30.72)}, known_users={2002})
        prev_parent = bot.router.parent_router
        prev_admin_id = bot.config.ALLOWED_USER_ID
        prev_webapp_url = bot.config.WEBAPP_URL
        orig_render_events = bot.render_events_map
        bot.config.ALLOWED_USER_ID = 777
        bot.config.WEBAPP_URL = "https://example.onrender.com"
        bot.WAITING_SUPPORT_USERS.clear()
        bot.SUPPORT_REPLY_TARGETS.clear()
        bot.router._parent_router = None
        dp.include_router(bot.router)
        mock_bot = MockBot()

        async def fake_render_events(http, items, radius_m, city_center=None):
            return b"\xff\xd8\xff\xe0fake-events-jpg"

        bot.render_events_map = fake_render_events
        try:
            cases = [
                (1, 2002, "Test", bot.BTN_EVENTS, None),
                (2, 2002, "Test", bot.BTN_HELP, None),
                (3, 2002, "Test", "Не строится маршрут на Аркадию", None),
                (4, 2002, "Test", bot.BTN_ACTIVE_USERS, None),
                (5, 777, "Admin", "/start", None),
                (6, 777, "Admin", bot.BTN_ACTIVE_USERS, None),
            ]
            for idx, uid, name, text, reply_to in cases:
                upd = Update(
                    update_id=idx,
                    message=Message(
                        message_id=idx,
                        date=datetime.datetime.now(),
                        chat=Chat(id=uid, type="private"),
                        from_user=User(id=uid, is_bot=False, first_name=name),
                        text=text,
                        reply_to_message=reply_to,
                    ),
                )
                await dp.feed_update(mock_bot, upd)

            forwarded_msg = Message(
                message_id=sent[2].chat_id and 103,
                date=datetime.datetime.now(),
                chat=Chat(id=777, type="private"),
                text=sent[2].text,
            )
            upd_reply = Update(
                update_id=7,
                message=Message(
                    message_id=7,
                    date=datetime.datetime.now(),
                    chat=Chat(id=777, type="private"),
                    from_user=User(id=777, is_bot=False, first_name="Admin"),
                    text="Исправлено, попробуйте снова",
                    reply_to_message=forwarded_msg,
                ),
            )
            await dp.feed_update(mock_bot, upd_reply)

            now = time.time()
            store.add(Event(now - 75 * 60, 46.49, 30.73, "Блокпост 10 Апреля", "checkpoint"), now)
            store.add(Event(now - 20 * 60, 46.47, 30.71, "Сегедская", "van"), now)
            upd_events_with_data = Update(
                update_id=8,
                message=Message(
                    message_id=8,
                    date=datetime.datetime.now(),
                    chat=Chat(id=2002, type="private"),
                    from_user=User(id=2002, is_bot=False, first_name="Test"),
                    text=bot.BTN_EVENTS,
                ),
            )
            await dp.feed_update(mock_bot, upd_events_with_data)

            class FakeAssetHttp:
                async def get(self, url, **kwargs):
                    if url.endswith("leaflet.css"):
                        return SimpleNamespace(status_code=200, content=b".leaflet-container{}")
                    if url.endswith("leaflet.js") or url.endswith("leaflet.min.js"):
                        return SimpleNamespace(status_code=200, content=b"window.L={};")
                    if url.endswith(".png"):
                        return SimpleNamespace(status_code=200, content=b"\x89PNG\r\n\x1a\n")
                    return SimpleNamespace(status_code=404, content=b"")

            main._asset_cache.clear()
            app = main.create_web_app(store, http=FakeAssetHttp())
            async with TestClient(TestServer(app)) as client:
                r_map = await client.get("/map")
                assert r_map.status == 200
                html_text = await r_map.text()
                assert "/assets/leaflet.js" in html_text and "/tiles/{z}/{x}/{y}.png" in html_text
                assert "Блокпост 10 Апреля" in html_text
                if shutil.which("node"):
                    scripts = re.findall(r"<script>(.*?)</script>", html_text, flags=re.S)
                    assert scripts
                    chk = subprocess.run(["node", "--check"], input=scripts[-1], text=True, capture_output=True)
                    assert chk.returncode == 0, chk.stderr
                r_api = await client.get("/api/events")
                assert r_api.status == 200
                data = await r_api.json()
                assert len(data["events"]) == 2
                r_js = await client.get("/assets/leaflet.js")
                assert r_js.status == 200 and b"window.L" in await r_js.read()
                r_css = await client.get("/assets/leaflet.css")
                assert r_css.status == 200
                r_tile = await client.get("/tiles/12/2397/1442.png")
                assert r_tile.status == 200
        finally:
            main._asset_cache.clear()
            bot.render_events_map = orig_render_events
            bot.router._parent_router = prev_parent
            bot.config.ALLOWED_USER_ID = prev_admin_id
            bot.config.WEBAPP_URL = prev_webapp_url
            bot.WAITING_SUPPORT_USERS.clear()
            bot.SUPPORT_REPLY_TARGETS.clear()

        assert sent[0].text == "Активных отметок нет."
        assert sent[0].reply_markup == bot.MAIN_KEYBOARD
        assert sent[1].text == "Введите сообщение, оно отправится разработчику, и он вам ответит."
        assert sent[1].reply_markup == bot.MAIN_KEYBOARD
        assert sent[2].chat_id == 777
        assert "📩 Сообщение в поддержку от пользователя:" in sent[2].text
        assert "Test (id: 2002)" in sent[2].text
        assert "Не строится маршрут на Аркадию" in sent[2].text
        assert sent[3].chat_id == 2002 and "отправлено разработчику" in sent[3].text
        assert sent[4].text == "Эта кнопка доступна только администратору."
        assert "Навигатор объезда" in sent[5].text and sent[5].reply_markup == bot.ADMIN_KEYBOARD
        assert "Активные пользователи (1):" in sent[6].text and "Test (id: 2002) 📍" in sent[6].text
        assert sent[7].chat_id == 2002 and "💬 Ответ разработчика:" in sent[7].text
        assert "Исправлено, попробуйте снова" in sent[7].text
        assert sent[8].chat_id == 777 and sent[8].text == "✅ Ответ отправлен пользователю."
        assert type(sent[9]).__name__ == "SendMessage"
        assert "Блокпосты (за 1.5 ч)" in sent[9].text and "ТЦК и патрули (за 1 ч)" in sent[9].text
        assert "Блокпост 10 Апреля" in sent[9].text and "Сегедская" in sent[9].text
        assert type(sent[10]).__name__ == "SendChatAction"
        assert type(sent[11]).__name__ == "SendPhoto"
        assert "Карта активных отметок" in sent[11].caption
        assert sent[11].reply_markup.inline_keyboard[0][0].web_app.url == "https://example.onrender.com/map"

    asyncio.run(verify_menu_buttons())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
