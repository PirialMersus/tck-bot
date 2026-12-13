"""Офлайн-проверки логики (без сети и без ключей): python selftest.py"""
import asyncio
import time

import extract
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
    assert not s.add(Event(now, 46.4801, 30.7201, "A2", "van"), now)  # дубль рядом
    assert not s.add(Event(now - 4000, 46.5, 30.7, "old", "van"), now)  # протухло
    assert len(s.active(now)) == 1
    assert s.remove_near(46.4802, 30.7202, 300) == 1 and not s.active(now)
    s.add(Event(now - 3000, 46.48, 30.72, "A", "van"), now)
    assert not s.active(now + 1000)  # TTL


def test_extract_clean():
    raw = '```json\n{"events":[{"place":"Привоз","place_normalized":"Привоз, Одеса","kind":"VAN?","status":"cleared","minutes_ago":"15"},{"foo":1}]}\n```'
    ev = extract.clean(extract._loads(raw))
    assert len(ev) == 1 and ev[0]["kind"] == "van" and ev[0]["status"] == "cleared" and ev[0]["minutes_ago"] == 15
    assert extract.clean(extract._loads("мусор")) == []


def test_routing():
    calls = []

    async def fake(http, o, d, polys):
        calls.append(polys)
        if not polys:
            return routing.Route(5000, 600, [[30.70, 46.48], [30.72, 46.48], [30.74, 46.48]])
        return routing.Route(6500, 780, [[30.70, 46.48], [30.72, 46.49], [30.74, 46.48]])

    routing._ors = fake
    now = time.time()
    on_route = Event(now, 46.48, 30.72, "X", "van")
    res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
    assert res.detoured and res.hits == [on_route] and not res.still and len(calls) == 2
    res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [], 350))
    assert not res.detoured and not res.hits

    async def fail_alt(http, o, d, polys):
        return None if polys else routing.Route(5000, 600, [[30.70, 46.48], [30.74, 46.48]])

    routing._ors = fail_alt
    res = asyncio.run(routing.build_route(None, (46.48, 30.70), (46.48, 30.74), [on_route], 350))
    assert not res.detoured and res.still == [on_route]


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
        print("ok", name)
