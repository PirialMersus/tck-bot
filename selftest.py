import asyncio
import io
import time
from types import SimpleNamespace

from PIL import Image

import bot
import extract
import geo
import map_render
import routing
from geo import circle_ring, haversine_m, min_dist_to_polyline_m, sample_points
from store import Event, Store


class FakeTelegramBot:
    def __init__(self):
        self.actions = []

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))


class FakeMessage:
    def __init__(self, text=None, location=None, user_id=1, chat_id=100):
        self.text = text
        self.location = location
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=chat_id)
        self.bot = FakeTelegramBot()
        self.answers = []
        self.photos = []

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))

    async def answer_photo(self, photo, caption=None, **kwargs):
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
            self.calls = 0

        async def get(self, url, params=None, headers=None, timeout=15):
            self.calls += 1
            q = params["q"]
            if "пусто" in q:
                return FakeResp(200, [])
            if "ошибка" in q:
                return FakeResp(500, [])
            if "далеко" in q:
                return FakeResp(200, [{"lat": "50.45", "lon": "30.52", "display_name": "Київ"}])
            return FakeResp(200, [{"lat": "46.44", "lon": "30.74", "display_name": "Фонтанська дорога, Одеса"}])

    http = FakeHttp()
    cache = {}
    assert asyncio.run(geo.geocode(http, "", cache)) is None
    res1 = asyncio.run(geo.geocode(http, "Фонтанская дорога", cache))
    assert res1 is not None and abs(res1[0] - 46.44) < 0.001
    res2 = asyncio.run(geo.geocode(http, "Фонтанская дорога", cache))
    assert res2 == res1 and http.calls == 1
    assert asyncio.run(geo.geocode(http, "пусто", cache)) is None
    assert asyncio.run(geo.geocode(http, "ошибка", cache)) is None
    assert asyncio.run(geo.geocode(http, "далеко", cache)) is None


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

        extract._get_client = lambda: FakeClient(FakeResp("вул. Фонтанська дорога, 25Ж"))
        assert asyncio.run(extract.normalize_place("фонтанка 25ж")) == "вул. Фонтанська дорога, 25Ж"

        extract._get_client = lambda: FakeClient(FakeResp('{"origin":"Фонтанська 25Ж","destination":"Фітнес Стадіум"}'))
        assert asyncio.run(extract.extract_route_points("от фонтанки к стадиону")) == ("Фонтанська 25Ж", "Фітнес Стадіум")

        extract._get_client = lambda: FakeClient(FakeResp("", fail=True))
        assert asyncio.run(extract.extract("тест")) == []
        assert asyncio.run(extract.normalize_place("тест")) == ""
        assert asyncio.run(extract.extract_route_points("тест")) is None
    finally:
        extract._get_client = orig_client


def test_parse_route_parts():
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж на фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж -> фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж → фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж => фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж — фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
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
            Event(now - 300, 46.445, 30.745, "Фонтанская дорога", "van"),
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
            png_bytes = asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350))
            assert png_bytes is not None and png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            img = Image.open(io.BytesIO(png_bytes))
            assert img.size == (map_render.MAP_WIDTH, map_render.MAP_HEIGHT)

        async def fail_tile(http, z, x, y):
            return None

        map_render._fetch_tile = fail_tile
        assert asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350)) is None
    finally:
        map_render._fetch_tile = orig_fetch


def test_bot_commands_and_modes():
    orig_geocode = bot.geocode
    orig_normalize = bot.normalize_place
    orig_extract_pts = bot.extract_route_points
    orig_build_route = bot.build_route
    orig_render = bot.render_route_map
    try:
        m_help = FakeMessage("/start")
        asyncio.run(bot.on_help(m_help))
        assert "Фонтанская дорога, 25Ж на фитнес-стадиум" in m_help.answers[0][0]

        store = Store(60)
        m_ev_empty = FakeMessage("/events")
        asyncio.run(bot.on_events(m_ev_empty, store))
        assert m_ev_empty.answers[0][0] == "Активных отметок нет."

        now = time.time()
        store.add(Event(now - 120, 46.445, 30.745, "Сегедская", "van"), now)
        store.add(Event(now - 3000, 46.455, 30.750, "10 Апреля", "checkpoint"), now)
        m_ev = FakeMessage("/events")
        asyncio.run(bot.on_events(m_ev, store))
        assert "микроавтобус (ТЦК)" in m_ev.answers[0][0] and "блокпост" in m_ev.answers[0][0]

        state = {"origin": None}
        m_loc = FakeMessage(location=SimpleNamespace(latitude=46.4285, longitude=30.7445))
        asyncio.run(bot.on_location(m_loc, state))
        assert state["origin"] == (46.4285, 30.7445)
        assert "Точку «откуда» запомнил" in m_loc.answers[0][0]

        async def fake_geocode(http, place, cache):
            p = place.lower()
            if "фонтан" in p:
                return (46.4285, 30.7445, "Фонтанська дорога, 25Ж")
            if "стадіум" in p or "стадиум" in p or "fitness" in p:
                return (46.4623, 30.7501, "Фітнес Стадіум")
            return None

        async def fake_normalize(place):
            return "Fitness Stadium" if "спорт" in place.lower() else ""

        async def fake_extract_pts(text):
            if "свободный запрос" in text:
                return ("Фонтанская 25Ж", "Фитнес-стадиум")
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

        bot.geocode = fake_geocode
        bot.normalize_place = fake_normalize
        bot.extract_route_points = fake_extract_pts
        bot.build_route = fake_build_clean
        bot.render_route_map = fake_render_ok

        m_pair = FakeMessage("Фонтанская дорога, 25Ж на фитнес-стадиум")
        asyncio.run(bot.on_text(m_pair, store, None, {}, {"origin": None}))
        assert len(m_pair.photos) == 1
        assert "Условно безопасный проезд" in m_pair.photos[0][1]
        assert m_pair.bot.actions == [(100, "upload_photo")]

        m_free = FakeMessage("свободный запрос")
        asyncio.run(bot.on_text(m_free, store, None, {}, {"origin": None}))
        assert len(m_free.photos) == 1

        m_no_origin = FakeMessage("неизвестно что")
        asyncio.run(bot.on_text(m_no_origin, store, None, {}, {"origin": None}))
        assert "Сначала пришли геопозицию" in m_no_origin.answers[0][0]

        m_with_origin = FakeMessage("спорт зал")
        asyncio.run(bot.on_text(m_with_origin, store, None, {}, {"origin": (46.4285, 30.7445)}))
        assert len(m_with_origin.photos) == 1

        m_missing = FakeMessage("куда-то туда -> никуда")
        asyncio.run(bot.on_text(m_missing, store, None, {}, {"origin": None}))
        assert "Не нашёл:" in m_missing.answers[0][0]

        async def fake_build_err(http, origin, dest, events):
            raise routing.RouteError("Маршрут не найден.")

        bot.build_route = fake_build_err
        m_err = FakeMessage("Фонтанская 25Ж -> фитнес-стадиум")
        asyncio.run(bot.on_text(m_err, store, None, {}, {"origin": None}))
        assert m_err.answers[0][0] == "Маршрут не найден."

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
        m_partial = FakeMessage("Фонтанская 25Ж -> фитнес-стадиум")
        asyncio.run(bot.on_text(m_partial, store, None, {}, {"origin": None}))
        assert len(m_partial.photos) == 1
        assert "Частичный объезд" in m_partial.photos[0][1]
        assert "Обошёл:" in m_partial.photos[0][1]
        assert "Рядом с объездом:" in m_partial.photos[0][1]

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
        m_long = FakeMessage("Фонтанская 25Ж -> фитнес-стадиум")
        asyncio.run(bot.on_text(m_long, store, None, {}, {"origin": None}))
        assert len(m_long.photos) == 1 and len(m_long.answers) == 1
        assert "&waypoints=" in m_long.answers[0][0]

        async def fake_render_none(http, origin, dest, res, events, radius_m):
            return None

        bot.render_route_map = fake_render_none
        m_no_img = FakeMessage("Фонтанская 25Ж -> фитнес-стадиум")
        asyncio.run(bot.on_text(m_no_img, store, None, {}, {"origin": None}))
        assert len(m_no_img.photos) == 0 and len(m_no_img.answers) == 1
    finally:
        bot.geocode = orig_geocode
        bot.normalize_place = orig_normalize
        bot.extract_route_points = orig_extract_pts
        bot.build_route = orig_build_route
        bot.render_route_map = orig_render


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
