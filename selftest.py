import asyncio
import io
import time

from PIL import Image

import bot
import extract
import map_render
import routing
from geo import circle_ring, haversine_m, min_dist_to_polyline_m, sample_points
from store import Event, Store


def test_geo():
    d = haversine_m(46.4825, 30.7233, 46.4825, 30.7333)
    assert 750 < d < 800, d
    ring = circle_ring(46.48, 30.72, 350)
    assert ring[0] == ring[-1] and len(ring) == 17
    assert all(abs(haversine_m(46.48, 30.72, la, lo) - 350) < 5 for lo, la in ring[:-1])
    line = [[30.70, 46.48], [30.74, 46.48]]
    assert min_dist_to_polyline_m(46.4805, 30.72, line) < 60
    assert min_dist_to_polyline_m(46.49, 30.72, line) > 1000
    pts = sample_points(line, 3)
    assert len(pts) == 3 and pts[0][1] < pts[1][1] < pts[2][1]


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


def test_extract_clean():
    raw = '```json\n{"events":[{"place":"Привоз","place_normalized":"Привоз, Одеса","kind":"VAN?","status":"cleared","minutes_ago":"15"},{"foo":1}]}\n```'
    ev = extract.clean(extract._loads(raw))
    assert len(ev) == 1 and ev[0]["kind"] == "van" and ev[0]["status"] == "cleared" and ev[0]["minutes_ago"] == 15
    assert extract.clean(extract._loads("мусор")) == []


def test_parse_route_parts():
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж на фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
    assert bot.parse_route_parts("Фонтанская дорога, 25Ж -> фитнес-стадиум") == ("Фонтанская дорога, 25Ж", "фитнес-стадиум")
    assert bot.parse_route_parts("от Привоза до Аркадии") == ("Привоза", "Аркадии")
    assert bot.parse_route_parts("ТЦ на Семёна Палия") is None
    assert bot.parse_route_parts("Аркадия") is None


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

        async def fake_ors_none(http, o, d, events, radius_m):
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

        async def fake_ors_clean(http, o, d, events, radius_m):
            return routing.Route(6800, 800, [[30.70, 46.48], [30.72, 46.495], [30.74, 46.48]])

        routing._osrm = fake_osrm_only_bad
        routing._ors_avoid_route = fake_ors_clean
        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert res.detoured and not res.still

        async def fake_osrm_points_via(http, points, alternatives=False):
            if len(points) == 3:
                via_lat, via_lon = points[1]
                if via_lat > 46.48:
                    return [routing.Route(6900, 810, [[30.70, 46.48], [via_lon, via_lat], [30.74, 46.48]])]
            return [routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])]

        routing._ors_avoid_route = fake_ors_none
        routing._osrm_points = fake_osrm_points_via
        res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
        assert res.detoured and not res.still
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
        res = routing.Result(
            route=routing.Route(3200, 420, [[30.740, 46.435], [30.735, 46.450], [30.748, 46.462]]),
            baseline=routing.Route(2600, 360, [[30.740, 46.435], [30.745, 46.445], [30.748, 46.462]]),
            hits=[events[0]],
            still=[],
            detoured=True,
        )
        png_bytes = asyncio.run(map_render.render_route_map(None, (46.435, 30.740), (46.462, 30.748), res, events, 350))
        assert png_bytes is not None and png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        img = Image.open(io.BytesIO(png_bytes))
        assert img.size == (map_render.MAP_WIDTH, map_render.MAP_HEIGHT)
    finally:
        map_render._fetch_tile = orig_fetch


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
