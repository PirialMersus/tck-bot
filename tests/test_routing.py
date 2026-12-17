import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

import config
import routing
from store import Event


@pytest.mark.asyncio
async def test_routing_osrm_errors():
    """Test OSRM error handling"""
    http = httpx.AsyncClient(timeout=5.0)

    # Test successful response parsing
    class MockResponse:
        def __init__(self, status_code, json_data):
            self.status_code = status_code
            self._json = json_data
            self.text = json.dumps(json_data)

        def json(self):
            return self._json

    # Mock http.get to return errors
    orig_get = http.get

    async def mock_get_429(*args, **kwargs):
        return MockResponse(429, {"error": "Too Many Requests"})

    async def mock_get_500(*args, **kwargs):
        return MockResponse(500, {"error": "Internal Server Error"})

    async def mock_get_success(*args, **kwargs):
        return MockResponse(
            200,
            {
                "routes": [
                    {
                        "distance": 1000.0,
                        "duration": 300.0,
                        "geometry": {"coordinates": [[30.7, 46.5], [30.8, 46.6]]},
                    }
                ]
            },
        )

    try:
        http.get = mock_get_429
        try:
            await routing._osrm(http, (46.5, 30.7), (46.6, 30.8))
            assert False, "Should have raised RouteError"
        except routing.RouteError as e:
            assert "429" in str(e)

        http.get = mock_get_500
        try:
            await routing._osrm(http, (46.5, 30.7), (46.6, 30.8))
            assert False, "Should have raised RouteError"
        except routing.RouteError as e:
            assert "500" in str(e)

        http.get = mock_get_success
        routes = await routing._osrm(http, (46.5, 30.7), (46.6, 30.8))
        assert len(routes) == 1
        assert routes[0].distance_m == 1000.0
    finally:
        http.get = orig_get
        await http.aclose()


@pytest.mark.asyncio
async def test_routing_ors_fallbacks():
    """Test ORS basic and avoid route fallbacks"""
    http = httpx.AsyncClient(timeout=5.0)

    class MockResponse:
        def __init__(self, status_code, json_data):
            self.status_code = status_code
            self._json = json_data

        def json(self):
            return self._json

    orig_post = http.post

    async def mock_post_none(*args, **kwargs):
        return MockResponse(200, {"features": []})

    async def mock_post_error(*args, **kwargs):
        raise Exception("Network error")

    async def mock_post_success(*args, **kwargs):
        return MockResponse(
            200,
            {
                "features": [
                    {
                        "properties": {"summary": {"distance": 1500.0, "duration": 400.0}},
                        "geometry": {"coordinates": [[30.7, 46.5], [30.8, 46.6]]},
                    }
                ]
            },
        )

    try:
        # Test _ors_basic_route with no API key
        config.ORS_API_KEY = ""
        result = await routing._ors_basic_route(http, (46.5, 30.7), (46.6, 30.8))
        assert result is None

        # Test with API key but empty features
        config.ORS_API_KEY = "test-key"
        http.post = mock_post_none
        result = await routing._ors_basic_route(http, (46.5, 30.7), (46.6, 30.8))
        assert result is None

        # Test with API key and network error
        http.post = mock_post_error
        result = await routing._ors_basic_route(http, (46.5, 30.7), (46.6, 30.8))
        assert result is None

        # Test with success
        http.post = mock_post_success
        result = await routing._ors_basic_route(http, (46.5, 30.7), (46.6, 30.8))
        assert result is not None
        assert result.distance_m == 1500.0
    finally:
        http.post = orig_post
        config.ORS_API_KEY = ""
        await http.aclose()


@pytest.mark.asyncio
async def test_routing_detour_logic():
    """Test detour waypoint selection and route comparison"""
    # Test circle_ring
    ring = routing.circle_ring(46.5, 30.7, 350)
    assert len(ring) > 0
    assert all(len(coord) == 2 for coord in ring)

    # Test _pick_better
    route_a = routing.Route(1000, 300, [[30.7, 46.5], [30.8, 46.6]])
    route_b = routing.Route(1200, 350, [[30.7, 46.5], [30.75, 46.55], [30.8, 46.6]])
    still_a = [(46.55, 30.75, "van")]
    still_b = []

    better_route, better_still = routing._pick_better(route_a, still_a, route_b, still_b)
    # route_b has fewer hits so should be better
    assert better_route is route_b
    assert better_still == []

    # Test with no improvement
    better_route2, better_still2 = routing._pick_better(route_b, still_b, route_a, still_a)
    assert better_route2 is route_b  # route_b already better


@pytest.mark.asyncio
async def test_routing_events_near():
    """Test events_near function"""
    events = [
        type("Event", (), {"lat": 46.5, "lon": 30.7, "kind": "van"})(),
        type("Event", (), {"lat": 46.6, "lon": 30.8, "kind": "patrol"})(),
    ]
    coords = [[30.7, 46.5], [30.71, 46.51], [30.72, 46.52]]

    nearby = routing.events_near(coords, events, 500)
    assert len(nearby) >= 1

    # Test with empty events
    nearby = routing.events_near(coords, [], 500)
    assert nearby == []

    # Test with empty coords
    nearby = routing.events_near([], events, 500)
    assert nearby == []


@pytest.mark.asyncio
@pytest.mark.parametrize("success_at", [1, 2, 3, 4, None])
async def test_ors_responses(monkeypatch, success_at):
    monkeypatch.setattr(config, "ORS_API_KEY", "dummy")
    http = AsyncMock()
    success = httpx.Response(
        200,
        json={
            "features": [
                {
                    "properties": {"summary": {"distance": 250, "duration": 35}},
                    "geometry": {"coordinates": [[0, 0], [1, 0]]},
                }
            ]
        },
    )
    attempts = [
        httpx.Response(503),
        OSError(),
        httpx.Response(200, json={"features": []}),
        httpx.Response(400),
        httpx.Response(400),
    ]
    if success_at:
        attempts[success_at - 1] = success
    http.post.side_effect = attempts
    points = [Event(time.time(), 0, x, "point", "van") for x in (0.25, 0.75)]
    result = await routing._ors_avoid_route(http, (0, 0), (0, 1), points, 200, hits=points)
    assert http.post.await_count == (success_at or 5)
    if success_at:
        assert result.distance_m == 250 and result.duration_s == 35
    else:
        assert result is None
    assert await routing._ors_post_avoid(http, (0, 0), (0, 1), []) is None


def test_order_and_route_comparison():
    path = [(0, 0), (0, 1), (0, 3)]
    assert routing._insert_waypoint_ordered(path, (0, 2)) == [(0, 0), (0, 1), (0, 2), (0, 3)]
    route = routing.Route(1000, 100, [[0, 0], [1, 0]])
    fast = routing.Route(1100, 80, route.coords)
    ev = Event(time.time(), 0, 0.5, "A", "van", 4)
    other = Event(time.time() - 3600, 0.003, 0.5, "B", "van")
    assert not routing._is_better_route(route, [ev], None, None)
    assert not routing._is_better_route(route, [ev], route, [ev])
    assert routing._is_better_route(route, [ev], fast, [ev])
    assert routing._is_better_route(route, [ev], route, [other])
    assert routing._min_clearance_m([], []) == float("inf")
    assert routing._route_risk_score([], []) == 0


@pytest.mark.asyncio
async def test_osrm_unavailable(monkeypatch):
    monkeypatch.setattr(routing.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(config, "ORS_API_KEY", "")
    http = AsyncMock()
    http.get.side_effect = OSError()
    with pytest.raises(routing.RouteError):
        await routing.build_route(http, (0, 0), (1, 1), [])
    assert http.get.await_count == 3
