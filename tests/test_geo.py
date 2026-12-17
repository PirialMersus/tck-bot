from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import geo
from geo import GeocodeMemoryCache


@pytest.mark.asyncio
async def test_geo_providers():
    """Test various geocoding providers"""
    http = httpx.AsyncClient(timeout=5.0)
    cache = GeocodeMemoryCache()

    # Mock http.get for different providers
    orig_get = http.get

    async def mock_get_nominatim(*args, **kwargs):
        class MockResp:
            status_code = 200

            def json(self):
                return [
                    {
                        "lat": "46.4825",
                        "lon": "30.7233",
                        "display_name": "Дерибасівська 1, Одеса, Україна",
                        "address": {"city": "Одеса", "road": "Дерибасівська", "house_number": "1"},
                    }
                ]

            text = '[{"lat": "46.4825", "lon": "30.7233"}]'

        return MockResp()

    async def mock_get_empty(*args, **kwargs):
        class MockResp:
            status_code = 200

            def json(self):
                return []

            text = "[]"

        return MockResp()

    async def mock_get_error(*args, **kwargs):
        raise Exception("Network error")

    try:
        # Test geocode with Nominatim success
        http.get = mock_get_nominatim
        result = await geo.geocode(http, "Дерибасівська 1", cache, storage=None)
        assert result is not None
        lat, lon, label = result
        assert abs(lat - 46.4825) < 0.01
        assert abs(lon - 30.7233) < 0.01

        # Test geocode with empty result
        http.get = mock_get_empty
        result = await geo.geocode(http, "nonexistent place", cache, storage=None)
        assert result is None

        # Test geocode with error
        http.get = mock_get_error
        result = await geo.geocode(http, "error place", cache, storage=None)
        assert result is None

    finally:
        http.get = orig_get
        await http.aclose()


@pytest.mark.asyncio
async def test_geo_reverse_geocode():
    """Test reverse_geocode function"""
    http = httpx.AsyncClient(timeout=5.0)
    cache = geo._reverse_cache
    cache.clear()

    # Mock provider functions
    orig_arcgis = geo._reverse_arcgis
    orig_photon = geo._reverse_photon
    orig_nominatim = geo._reverse_nominatim

    async def mock_reverse_success(http, lat, lon):
        return "Дерибасівська 1, Одеса"

    async def mock_reverse_none(http, lat, lon):
        return ""

    try:
        # Test with first provider success
        geo._reverse_arcgis = mock_reverse_success
        geo._reverse_photon = mock_reverse_none
        geo._reverse_nominatim = mock_reverse_none

        result = await geo.reverse_geocode(http, 46.4825, 30.7233)
        assert result == "Дерибасівська 1, Одеса"

        # Test cache hit
        result2 = await geo.reverse_geocode(http, 46.4825, 30.7233)
        assert result2 == "Дерибасівська 1, Одеса"

        # Test all providers fail
        cache.clear()
        geo._reverse_arcgis = mock_reverse_none
        result = await geo.reverse_geocode(http, 46.4825, 30.7233)
        assert result == ""

    finally:
        geo._reverse_arcgis = orig_arcgis
        geo._reverse_photon = orig_photon
        geo._reverse_nominatim = orig_nominatim
        await http.aclose()


@pytest.mark.asyncio
async def test_geo_haversine_and_distance():
    """Test haversine and distance functions"""
    # Test haversine_m
    dist = geo.haversine_m(46.5, 30.7, 46.5, 30.8)
    assert dist > 0
    assert dist < 10000  # ~7km

    # Same point
    dist = geo.haversine_m(46.5, 30.7, 46.5, 30.7)
    assert dist == 0

    # Test min_dist_to_polyline_m
    coords = [[30.7, 46.5], [30.71, 46.51], [30.72, 46.52]]
    dist = geo.min_dist_to_polyline_m(46.505, 30.705, coords)
    assert dist >= 0

    # Test with empty coords
    dist = geo.min_dist_to_polyline_m(46.5, 30.7, [])
    assert dist == float("inf")

    # Test circle_ring
    ring = geo.circle_ring(46.5, 30.7, 100)
    assert len(ring) > 0

    # Test sample_points
    points = geo.sample_points(coords, 2)
    assert len(points) <= 3


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [200, 429, 500])
async def test_reverse_responses(code, monkeypatch):
    monkeypatch.setattr(geo, "_nominatim_blocked_until", 0)
    monkeypatch.setattr(geo, "_last_nominatim_ts", 0)
    monkeypatch.setattr(geo, "_nominatim_last_block_code", 0)
    http = AsyncMock()
    data = {
        "address": {"road": "A", "house_number": "1"},
        "features": [{"properties": {"street": "A", "housenumber": "1"}}],
    }
    http.get.return_value = SimpleNamespace(status_code=code, json=lambda: data)
    expected = "A, 1" if code == 200 else ""
    for provider in (geo._reverse_photon, geo._reverse_nominatim):
        assert await provider(http, 1, 2) == expected
    if code == 429:
        assert not await geo._reverse_nominatim(http, 1, 2)
        assert http.get.await_count == 2
    if code == 200:
        data["features"][0]["properties"] = {"name": "X", "street": "A"}
        assert await geo._reverse_photon(http, 1, 2) == "X, A"
        data["features"] = []
        assert not await geo._reverse_photon(http, 1, 2)
        http.get.side_effect = OSError()
        monkeypatch.setattr(geo, "_last_nominatim_ts", 0)
        for provider in (geo._reverse_arcgis, geo._reverse_photon, geo._reverse_nominatim):
            assert not await provider(http, 1, 2)
