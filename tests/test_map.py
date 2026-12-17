from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

import map_render


@pytest.mark.asyncio
async def test_map_render_functions():
    """Test map_render utility functions"""
    # Test _lat_lon_to_world_px
    x, y = map_render._lat_lon_to_world_px(46.5, 30.7, 10)
    assert x > 0
    assert y > 0

    # Test _meters_to_px
    px = map_render._meters_to_px(1000, 46.5, 10)
    assert px > 0

    # Test _select_focus_points
    class MockResult:
        class Route:
            coords = [[30.7, 46.5], [30.8, 46.6]]

        route = Route()
        baseline = Route()
        detoured = False

    events = [type("Event", (), {"lat": 46.5, "lon": 30.7})()]
    points = map_render._select_focus_points((46.5, 30.7), (46.6, 30.8), MockResult(), events, 350)
    assert len(points) >= 2

    # Test _choose_zoom_and_center
    points = [(46.5, 30.7), (46.6, 30.8)]
    zoom, cx, cy = map_render._choose_zoom_and_center(points)
    assert 0 <= zoom <= 16
    left, bottom = map_render._lat_lon_to_world_px(*points[0], zoom)
    right, top = map_render._lat_lon_to_world_px(*points[1], zoom)
    assert left < cx < right and top < cy < bottom


@pytest.mark.asyncio
async def test_tile_cache_and_expiry(monkeypatch):
    monkeypatch.setattr(map_render, "_tile_cache", OrderedDict())
    http = AsyncMock()
    http.get.return_value = SimpleNamespace(status_code=200, content=b"tile")
    assert await map_render.fetch_tile_bytes(None, 2, 3, 1) is None
    assert await map_render.fetch_tile_bytes(http, 2, 3, -1) is None
    assert await map_render.fetch_tile_bytes(http, 2, 3, 1) == b"tile"
    assert await map_render.fetch_tile_bytes(http, 2, -1, 1) == b"tile"
    http.get.assert_awaited_once()
    map_render._tile_cache[(2, 3, 1)] = (b"expired", 0)
    http.get.side_effect = OSError()
    assert await map_render.fetch_tile_bytes(http, 2, 3, 1) is None


def test_map_badge_and_zoom():
    assert map_render._choose_zoom_and_center([(0, 0), (80, 170)])[0] == 10
    img = Image.new("RGBA", (map_render.MAP_WIDTH, map_render.MAP_HEIGHT))
    draw = ImageDraw.Draw(img)
    result = SimpleNamespace(
        detoured=True,
        route=SimpleNamespace(duration_s=120),
        baseline=SimpleNamespace(duration_s=60),
        still=[],
    )
    base = [(200, 200), (400, 200)]
    map_render._draw_detour_time_badge(draw, base + [(300, 400)] + base, base, result, [])
    assert img.getbbox() is not None


def test_patrol_labels_identify_tck():
    import bot

    assert bot.KIND_RU["patrol"] == "патруль ТЦК"
    assert "патрулей ТЦК" in bot.HELP and "патрулей ТЦК" in bot.BOT_DESCRIPTION
    labels = {item["icon"]: item["label"] for item in map_render._event_legend_items()}
    assert labels["patrol"] == "П: Патруль ТЦК"
    page = map_render.build_interactive_map_html()
    assert "Патруль ТЦК" in page and "патруль ТЦК" in page
