import asyncio
import io
import json
import logging
import math
import re
import time
from collections import OrderedDict
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from geo import haversine_m, min_dist_to_polyline_m

log = logging.getLogger("map_render")

TILE_SIZE = 256
MAP_WIDTH = 1440
MAP_HEIGHT = 1080
TILE_URLS = (
    "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    "https://a.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png",
)
TILE_HEADERS = {"User-Agent": "OdesaRouteBot/1.0 (personal-telegram-bot)"}
EARTH_CIRCUMFERENCE_M = 40075016.686

_tile_cache: OrderedDict[tuple[int, int, int], bytes] = OrderedDict()
_tile_sem = asyncio.Semaphore(8)

FONT_CANDIDATES_REGULAR = (
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Verdana.ttf",
    "/System/Library/Fonts/Geneva.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
)

FONT_CANDIDATES_BOLD = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
)


@lru_cache(maxsize=16)
def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = FONT_CANDIDATES_BOLD if bold else FONT_CANDIDATES_REGULAR
    for path in candidates:
        try:
            font = ImageFont.truetype(path, size=size)
            if font.getmask("ТЦКБП").size[0] > 0:
                return font
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _lat_lon_to_world_px(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    clamped_lat = max(-85.0511, min(85.0511, lat))
    scale = (1 << zoom) * TILE_SIZE
    x = (lon + 180.0) / 360.0 * scale
    lat_rad = math.radians(clamped_lat)
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * scale
    return x, y


def _meters_to_px(meters: float, lat: float, zoom: int) -> float:
    scale = (1 << zoom) * TILE_SIZE
    meters_per_px = EARTH_CIRCUMFERENCE_M * math.cos(math.radians(lat)) / scale
    return meters / max(meters_per_px, 1e-6)


def _select_focus_points(origin, dest, result, events, radius_m: float) -> list[tuple[float, float]]:
    pts = [(origin[0], origin[1]), (dest[0], dest[1])]
    pts.extend((la, lo) for lo, la in result.route.coords[:: max(1, len(result.route.coords) // 40)])
    if result.detoured:
        pts.extend((la, lo) for lo, la in result.baseline.coords[:: max(1, len(result.baseline.coords) // 30)])
    corridor_m = max(radius_m * 3.5, 1800.0)
    for ev in events:
        if min_dist_to_polyline_m(ev.lat, ev.lon, result.route.coords) <= corridor_m:
            pts.append((ev.lat, ev.lon))
    return pts


def _choose_zoom_and_center(points: list[tuple[float, float]], max_zoom: int = 16) -> tuple[int, float, float]:
    min_lat = min(p[0] for p in points)
    max_lat = max(p[0] for p in points)
    min_lon = min(p[1] for p in points)
    max_lon = max(p[1] for p in points)

    usable_w = MAP_WIDTH - 120
    usable_h = MAP_HEIGHT - 170

    for z in range(max_zoom, 10, -1):
        x1, y1 = _lat_lon_to_world_px(max_lat, min_lon, z)
        x2, y2 = _lat_lon_to_world_px(min_lat, max_lon, z)
        if (x2 - x1) <= usable_w and (y2 - y1) <= usable_h:
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0 - 12.0
            return z, cx, cy

    z = 10
    x1, y1 = _lat_lon_to_world_px(max_lat, min_lon, z)
    x2, y2 = _lat_lon_to_world_px(min_lat, max_lon, z)
    return z, (x1 + x2) / 2.0, (y1 + y2) / 2.0 - 12.0


async def fetch_tile_bytes(http, z: int, x: int, y: int) -> bytes | None:
    if http is None:
        return None
    n = 1 << z
    wrapped_x = x % n
    if y < 0 or y >= n:
        return None
    key = (z, wrapped_x, y)
    cached = _tile_cache.get(key)
    if cached is not None:
        _tile_cache.move_to_end(key)
        return cached

    async with _tile_sem:
        for template in TILE_URLS:
            url = template.format(z=z, x=wrapped_x, y=y)
            try:
                resp = await http.get(url, headers=TILE_HEADERS, timeout=10)
                if resp.status_code == 200 and resp.content:
                    _tile_cache[key] = resp.content
                    _tile_cache.move_to_end(key)
                    while len(_tile_cache) > 512:
                        _tile_cache.popitem(last=False)
                    return resp.content
            except Exception:
                continue
    return None


async def _fetch_tile(http, z: int, x: int, y: int) -> Image.Image | None:
    raw = await fetch_tile_bytes(http, z, x, y)
    if raw is None:
        return None
    try:
        return Image.open(io.BytesIO(raw)).convert("RGBA")
    except Exception:
        n = 1 << z
        _tile_cache.pop((z, x % n, y), None)
        return None


async def _build_basemap(http, zoom: int, top_left_wx: float, top_left_wy: float) -> Image.Image | None:
    tx_start = int(math.floor(top_left_wx / TILE_SIZE))
    ty_start = int(math.floor(top_left_wy / TILE_SIZE))
    tx_end = int(math.floor((top_left_wx + MAP_WIDTH) / TILE_SIZE))
    ty_end = int(math.floor((top_left_wy + MAP_HEIGHT) / TILE_SIZE))

    coords = [(tx, ty) for ty in range(ty_start, ty_end + 1) for tx in range(tx_start, tx_end + 1)]
    tiles = await asyncio.gather(*(_fetch_tile(http, zoom, tx, ty) for tx, ty in coords))
    if not any(t is not None for t in tiles):
        return None

    canvas = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (236, 239, 244, 255))
    for (tx, ty), tile_img in zip(coords, tiles):
        if tile_img is None:
            continue
        px = int(round(tx * TILE_SIZE - top_left_wx))
        py = int(round(ty * TILE_SIZE - top_left_wy))
        canvas.alpha_composite(tile_img, dest=(px, py))
    return canvas


def _draw_dashed_polyline(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], color, width: int, dash_px: float = 12.0, gap_px: float = 9.0):
    if len(pts) < 2:
        return
    draw_on = True
    remaining = dash_px
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        dx = x2 - x1
        dy = y2 - y1
        seg_len = math.hypot(dx, dy)
        if seg_len < 0.5:
            continue
        pos = 0.0
        ux, uy = dx / seg_len, dy / seg_len
        while pos < seg_len:
            step = min(remaining, seg_len - pos)
            if draw_on:
                sx, sy = x1 + ux * pos, y1 + uy * pos
                ex, ey = x1 + ux * (pos + step), y1 + uy * (pos + step)
                draw.line([(sx, sy), (ex, ey)], fill=color, width=width)
            pos += step
            remaining -= step
            if remaining <= 1e-6:
                draw_on = not draw_on
                remaining = dash_px if draw_on else gap_px


def _draw_solid_route(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], fill_color, outline_color):
    if len(pts) < 2:
        return
    draw.line(pts, fill=outline_color, width=10, joint="curve")
    draw.line(pts, fill=fill_color, width=6, joint="curve")
    for x, y in (pts[0], pts[-1]):
        draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=fill_color)


def _short_place(place: str, limit: int = 26) -> str:
    clean = " ".join((place or "").split())
    clean = clean.split(",")[0].strip()
    replacements = (
        (r"^(?:вулиця|улица)\s+", "ул. "),
        (r"^(?:провулок|переулок)\s+", "пер. "),
        (r"^проспект\s+", "пр. "),
        (r"^(?:площа|площадь)\s+", "пл. "),
        (r"^бульвар\s+", "бул. "),
    )
    for pattern, repl in replacements:
        clean = re.sub(pattern, repl, clean, flags=re.IGNORECASE)
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _age_label(ts: float, now: float) -> str:
    mins = max(0, int((now - ts) // 60))
    if mins < 60:
        return f"{mins}м"
    return f"{mins // 60}ч"


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int], margin: int = 4) -> bool:
    return not (a[2] + margin <= b[0] or b[2] + margin <= a[0] or a[3] + margin <= b[1] or b[3] + margin <= a[1])


def _place_pill_label(
    draw: ImageDraw.ImageDraw,
    anchor_x: float,
    anchor_y: float,
    text: str,
    font,
    bg_color,
    occupied: list[tuple[int, int, int, int]],
):
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x, pad_y = 6, 3
    bw = tw + pad_x * 2
    bh = th + pad_y * 2

    candidates = [
        (anchor_x - bw / 2, anchor_y + 21),
        (anchor_x - bw / 2, anchor_y - 21 - bh),
        (anchor_x + 21, anchor_y - bh / 2),
        (anchor_x - 21 - bw, anchor_y - bh / 2),
        (anchor_x + 18, anchor_y + 18),
        (anchor_x - 18 - bw, anchor_y + 18),
        (anchor_x + 18, anchor_y - 18 - bh),
        (anchor_x - 18 - bw, anchor_y - 18 - bh),
    ]

    chosen_box = None
    for cx, cy in candidates:
        x1 = max(12, min(MAP_WIDTH - bw - 12, int(round(cx))))
        y1 = max(78, min(MAP_HEIGHT - bh - 56, int(round(cy))))
        rect = (x1, y1, x1 + bw, y1 + bh)
        if all(not _boxes_overlap(rect, occ) for occ in occupied):
            chosen_box = rect
            break

    if chosen_box is None:
        return

    occupied.append(chosen_box)
    x1, y1, x2, y2 = chosen_box
    draw.rounded_rectangle((x1, y1, x2, y2), radius=6, fill=bg_color, outline=(255, 255, 255, 225), width=1)
    draw.text((x1 + pad_x - bbox[0], y1 + pad_y - bbox[1]), text, font=font, fill=(255, 255, 255, 255))


def _draw_endpoint_marker(draw: ImageDraw.ImageDraw, x: float, y: float, letter: str, fill_color, font):
    r = 14
    draw.ellipse((x - r - 2, y - r - 2, x + r + 2, y + r + 2), fill=(255, 255, 255, 245))
    draw.ellipse((x - r, y - r, x + r, y + r), fill=fill_color, outline=(15, 23, 42, 230), width=2)
    bbox = draw.textbbox((0, 0), letter, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((x - tw / 2 - bbox[0], y - th / 2 - bbox[1]), letter, font=font, fill=(255, 255, 255, 255))


def _draw_event_marker(draw: ImageDraw.ImageDraw, x: float, y: float, kind: str, symbol_font):
    if kind == "checkpoint":
        r = 13
        outer = [(x, y - r - 2), (x + r + 2, y), (x, y + r + 2), (x - r - 2, y)]
        inner = [(x, y - r), (x + r, y), (x, y + r), (x - r, y)]
        draw.polygon(outer, fill=(255, 255, 255, 245))
        draw.polygon(inner, fill=(126, 34, 206, 250), outline=(59, 7, 100, 255))
        code = "Б"
    else:
        r = 12
        draw.ellipse((x - r - 2, y - r - 2, x + r + 2, y + r + 2), fill=(255, 255, 255, 245))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=(220, 38, 38, 250), outline=(127, 29, 29, 255), width=2)
        code = "Т"
    bbox = draw.textbbox((0, 0), code, font=symbol_font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((x - tw / 2 - bbox[0], y - th / 2 - bbox[1]), code, font=symbol_font, fill=(255, 255, 255, 255))


def _draw_hud_chrome(draw: ImageDraw.ImageDraw, status_title: str, detail: str, accent):
    title_font = _load_font(17, bold=True)
    sub_font = _load_font(13, bold=False)
    draw.rounded_rectangle((14, 12, MAP_WIDTH - 14, 68), radius=12, fill=(15, 23, 42, 215))
    draw.rounded_rectangle((14, 12, 22, 68), radius=4, fill=accent)
    draw.text((34, 19), status_title, font=title_font, fill=(255, 255, 255, 255))
    draw.text((34, 43), detail, font=sub_font, fill=(203, 213, 225, 255))
    bar_y1 = MAP_HEIGHT - 46
    draw.rounded_rectangle((14, bar_y1, MAP_WIDTH - 14, MAP_HEIGHT - 12), radius=10, fill=(15, 23, 42, 215))
    return (bar_y1 + MAP_HEIGHT - 12) / 2


def _draw_event_legend_items(draw: ImageDraw.ImageDraw, cursor_x: int, center_y: float, legend_font):
    draw.ellipse((cursor_x, center_y - 7, cursor_x + 14, center_y + 7), fill=(220, 38, 38, 255), outline=(255, 255, 255, 240), width=1)
    cursor_x += 20
    tck_label = "ТЦК (бус/патруль)"
    draw.text((cursor_x, center_y - 8), tck_label, font=legend_font, fill=(241, 245, 249, 255))
    cursor_x += int(draw.textlength(tck_label, font=legend_font)) + 20

    cx_bp = cursor_x + 7
    draw.polygon([(cx_bp, center_y - 8), (cx_bp + 8, center_y), (cx_bp, center_y + 8), (cx_bp - 8, center_y)], fill=(126, 34, 206, 255), outline=(255, 255, 255, 240))
    cursor_x += 21
    draw.text((cursor_x, center_y - 8), "Блокпост", font=legend_font, fill=(241, 245, 249, 255))


def _draw_hud(overlay: Image.Image, result, visible_events: list):
    draw = ImageDraw.Draw(overlay)
    legend_font = _load_font(13, bold=False)

    km = result.route.distance_m / 1000.0
    mins = round(result.route.duration_s / 60.0)
    if not result.hits:
        status_title = "УСЛОВНО БЕЗОПАСНЫЙ ПРОЕЗД"
        accent = (34, 197, 94, 255)
        detail = f"На пути отметок нет • {km:.1f} км • ~{mins} мин"
    elif result.detoured and not result.still:
        extra = round((result.route.duration_s - result.baseline.duration_s) / 60.0)
        status_title = "УСЛОВНО БЕЗОПАСНЫЙ ОБЪЕЗД"
        accent = (34, 197, 94, 255)
        detail = f"Опасные точки обойдены • {km:.1f} км • ~{mins} мин ({extra:+d} мин)"
    elif result.detoured and result.still:
        extra = round((result.route.duration_s - result.baseline.duration_s) / 60.0)
        status_title = "ЧАСТИЧНЫЙ ОБЪЕЗД: ЧАСТЬ ТОЧЕК ОБОЙДЕНА"
        accent = (245, 158, 11, 255)
        detail = f"Рядом осталось: {len(result.still)} отм. • {km:.1f} км • ~{mins} мин ({extra:+d} мин)"
    else:
        status_title = "ВНИМАНИЕ: РЯДОМ ЕСТЬ ОТМЕТКИ"
        accent = (245, 158, 11, 255)
        count_risk = len(result.still or result.hits)
        detail = f"Около пути: {count_risk} отм. • {km:.1f} км • ~{mins} мин"

    tck_count = sum(1 for e in visible_events if e.kind != "checkpoint")
    cp_count = sum(1 for e in visible_events if e.kind == "checkpoint")
    if tck_count or cp_count:
        detail += f" • На карте: ТЦК {tck_count}, БП {cp_count}"

    center_y = _draw_hud_chrome(draw, status_title, detail, accent)
    cursor_x = 28

    route_color = (22, 163, 74, 255) if not result.still else (217, 119, 6, 255)
    draw.line([(cursor_x, center_y), (cursor_x + 22, center_y)], fill=route_color, width=5)
    cursor_x += 28
    route_label = "Безопасный путь" if not result.still else "Маршрут с риском"
    draw.text((cursor_x, center_y - 8), route_label, font=legend_font, fill=(241, 245, 249, 255))
    cursor_x += int(draw.textlength(route_label, font=legend_font)) + 20

    if result.detoured:
        _draw_dashed_polyline(draw, [(cursor_x, center_y), (cursor_x + 24, center_y)], (239, 68, 68, 235), width=3, dash_px=6, gap_px=4)
        cursor_x += 30
        direct_label = "Прямой (опасный)"
        draw.text((cursor_x, center_y - 8), direct_label, font=legend_font, fill=(241, 245, 249, 255))
        cursor_x += int(draw.textlength(direct_label, font=legend_font)) + 20

    _draw_event_legend_items(draw, cursor_x, center_y, legend_font)


def _draw_events_hud(overlay: Image.Image, events: list, visible_events: list):
    draw = ImageDraw.Draw(overlay)
    legend_font = _load_font(13, bold=False)
    tck_count = sum(1 for e in events if e.kind != "checkpoint")
    cp_count = sum(1 for e in events if e.kind == "checkpoint")
    detail = f"На карте: {len(visible_events)} из {len(events)} • ТЦК (1 ч): {tck_count} • Блокпосты (1.5 ч): {cp_count}"
    center_y = _draw_hud_chrome(draw, "АКТИВНЫЕ ОТМЕТКИ НА КАРТЕ", detail, (59, 130, 246, 255))
    _draw_event_legend_items(draw, 28, center_y, legend_font)


def _composite_event_zones(base: Image.Image, events, to_px, zoom: int, radius_m: float):
    zones_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
    zones_draw = ImageDraw.Draw(zones_layer)
    visible_events = []
    for ev in events:
        ex, ey = to_px(ev.lat, ev.lon)
        if -60 <= ex <= MAP_WIDTH + 60 and -60 <= ey <= MAP_HEIGHT + 60:
            visible_events.append((ev, ex, ey))
            r_px = max(16.0, min(140.0, _meters_to_px(radius_m, ev.lat, zoom)))
            if ev.kind == "checkpoint":
                fill_rgba = (147, 51, 234, 48)
                edge_rgba = (126, 34, 206, 175)
            else:
                fill_rgba = (239, 68, 68, 46)
                edge_rgba = (220, 38, 38, 165)
            zones_draw.ellipse((ex - r_px, ey - r_px, ex + r_px, ey + r_px), fill=fill_rgba, outline=edge_rgba, width=2)
    return Image.alpha_composite(base, zones_layer), visible_events


def _draw_event_markers_and_labels(markers_draw: ImageDraw.ImageDraw, visible_events: list, occupied: list, symbol_font, label_font, now: float, label_limit: int = 12):
    for _, ex, ey in visible_events:
        occupied.append((int(ex - 15), int(ey - 15), int(ex + 15), int(ey + 15)))
    for ev, ex, ey in visible_events:
        _draw_event_marker(markers_draw, ex, ey, ev.kind, symbol_font)
    for ev, ex, ey in visible_events[:label_limit]:
        tag = "БП" if ev.kind == "checkpoint" else "ТЦК"
        bg = (107, 33, 168, 230) if ev.kind == "checkpoint" else (185, 28, 28, 230)
        text = f"{tag}: {_short_place(ev.place)} ({_age_label(ev.ts, now)})"
        _place_pill_label(markers_draw, ex, ey, text, label_font, bg, occupied)


def _encode_jpeg(base: Image.Image, overlay: Image.Image) -> bytes:
    final_img = Image.alpha_composite(base, overlay).convert("RGB")
    out = io.BytesIO()
    final_img.save(out, format="JPEG", quality=88, optimize=True)
    return out.getvalue()


async def render_route_map(http, origin, dest, result, events, radius_m: float) -> bytes | None:
    try:
        points = _select_focus_points(origin, dest, result, events, radius_m)
        zoom, center_wx, center_wy = _choose_zoom_and_center(points)
        top_left_wx = center_wx - MAP_WIDTH / 2.0
        top_left_wy = center_wy - MAP_HEIGHT / 2.0

        base = await _build_basemap(http, zoom, top_left_wx, top_left_wy)
        if base is None:
            return None

        def to_px(lat: float, lon: float) -> tuple[float, float]:
            wx, wy = _lat_lon_to_world_px(lat, lon, zoom)
            return wx - top_left_wx, wy - top_left_wy

        base, visible_events = _composite_event_zones(base, events, to_px, zoom, radius_m)

        routes_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
        routes_draw = ImageDraw.Draw(routes_layer)

        if result.detoured and len(result.baseline.coords) >= 2:
            base_pts = [to_px(lat, lon) for lon, lat in result.baseline.coords]
            _draw_dashed_polyline(routes_draw, base_pts, (220, 38, 38, 195), width=4)

        main_pts = [to_px(lat, lon) for lon, lat in result.route.coords]
        if not result.still:
            _draw_solid_route(routes_draw, main_pts, (22, 163, 74, 245), (255, 255, 255, 235))
        else:
            _draw_solid_route(routes_draw, main_pts, (217, 119, 6, 245), (255, 255, 255, 235))

        base = Image.alpha_composite(base, routes_layer)

        markers_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
        markers_draw = ImageDraw.Draw(markers_layer)
        symbol_font = _load_font(13, bold=True)
        label_font = _load_font(11, bold=True)
        now = time.time()

        ax, ay = to_px(origin[0], origin[1])
        bx, by = to_px(dest[0], dest[1])
        occupied = [
            (int(ax - 16), int(ay - 16), int(ax + 16), int(ay + 16)),
            (int(bx - 16), int(by - 16), int(bx + 16), int(by + 16)),
        ]
        _draw_event_markers_and_labels(markers_draw, visible_events, occupied, symbol_font, label_font, now)

        _draw_endpoint_marker(markers_draw, ax, ay, "А", (37, 99, 235, 255), symbol_font)
        _draw_endpoint_marker(markers_draw, bx, by, "Б", (15, 23, 42, 255), symbol_font)

        _draw_hud(markers_layer, result, [ev for ev, _, _ in visible_events])
        return _encode_jpeg(base, markers_layer)
    except Exception as exc:
        log.warning("render_route_map failed: %s: %s", type(exc).__name__, exc)
        return None


def _is_generic_city_place(place: str) -> bool:
    clean = " ".join((place or "").strip().lower().split())
    return clean in {"одеса", "одесса", "чорноморськ", "черноморск", "южне", "южный"}


def _prepare_overview_events(events: list, city_center: tuple[float, float] | None):
    specific = [ev for ev in events if not _is_generic_city_place(ev.place)]
    pool = specific if specific else list(events)

    deduped = []
    for ev in pool:
        too_close = any(
            (existing.kind == ev.kind and haversine_m(existing.lat, existing.lon, ev.lat, ev.lon) < 180)
            or haversine_m(existing.lat, existing.lon, ev.lat, ev.lon) < 100
            for existing in deduped
        )
        if not too_close:
            deduped.append(ev)

    focus_points = [(ev.lat, ev.lon) for ev in deduped]
    if city_center is not None:
        in_city = [
            (ev.lat, ev.lon)
            for ev in deduped
            if haversine_m(city_center[0], city_center[1], ev.lat, ev.lon) <= 14000
        ]
        if len(in_city) >= 2:
            focus_points = in_city
    return deduped, focus_points


async def render_events_map(
    http,
    events,
    radius_m: float,
    city_center: tuple[float, float] | None = None,
) -> bytes | None:
    if not events or http is None:
        return None
    try:
        map_events, points = _prepare_overview_events(list(events), city_center)
        max_zoom = 14 if len(points) == 1 else 14
        zoom, center_wx, center_wy = _choose_zoom_and_center(points, max_zoom=max_zoom)
        top_left_wx = center_wx - MAP_WIDTH / 2.0
        top_left_wy = center_wy - MAP_HEIGHT / 2.0

        base = await _build_basemap(http, zoom, top_left_wx, top_left_wy)
        if base is None:
            return None

        def to_px(lat: float, lon: float) -> tuple[float, float]:
            wx, wy = _lat_lon_to_world_px(lat, lon, zoom)
            return wx - top_left_wx, wy - top_left_wy

        base, visible_events = _composite_event_zones(base, map_events, to_px, zoom, radius_m)

        markers_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
        markers_draw = ImageDraw.Draw(markers_layer)
        symbol_font = _load_font(13, bold=True)
        label_font = _load_font(12, bold=True)
        _draw_event_markers_and_labels(
            markers_draw,
            visible_events,
            [],
            symbol_font,
            label_font,
            time.time(),
            label_limit=28,
        )

        _draw_events_hud(markers_layer, list(events), [ev for ev, _, _ in visible_events])
        return _encode_jpeg(base, markers_layer)
    except Exception as exc:
        log.warning("render_events_map failed: %s: %s", type(exc).__name__, exc)
        return None


def build_interactive_map_html(initial_payload: dict | None = None) -> str:
    initial_json = json.dumps(initial_payload, ensure_ascii=False).replace("</", "<\\/") if initial_payload is not None else "null"
    return """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Карта активных отметок</title>
<link rel="stylesheet" href="/assets/leaflet.css">
<script src="https://telegram.org/js/telegram-web-app.js" async></script>
<script src="/assets/leaflet.js"></script>
<style>
  html, body { margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; }
  body { display: flex; flex-direction: column; height: 100vh; height: 100dvh; }
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 12px; background: #0f172a; border-bottom: 1px solid #1e293b; z-index: 1000; flex: 0 0 auto; }
  .stats { font-size: 13px; color: #cbd5e1; font-weight: 600; }
  .filters { display: flex; gap: 6px; flex-wrap: wrap; }
  .btn { border: 1px solid #334155; background: #1e293b; color: #e2e8f0; border-radius: 8px; padding: 6px 10px; font-size: 12px; font-weight: 600; cursor: pointer; }
  .btn.active { background: #2563eb; border-color: #3b82f6; color: #ffffff; }
  .map-wrap { position: relative; flex: 1 1 auto; min-height: 240px; width: 100%; }
  #map { position: absolute; inset: 0; background: #1e293b; }
  .marker-badge { width: 26px; height: 26px; border-radius: 50%; border: 2px solid #ffffff; color: #ffffff; font-weight: 700; font-size: 12px; display: flex; align-items: center; justify-content: center; box-shadow: 0 2px 6px rgba(0,0,0,0.45); }
  .marker-tck { background: #dc2626; }
  .marker-bp { background: #7e22ce; border-radius: 6px; transform: rotate(45deg); }
  .marker-bp span { transform: rotate(-45deg); display: inline-block; }
  .leaflet-popup-content { font-size: 13px; line-height: 1.4; color: #0f172a; }
</style>
</head>
<body>
<div class="toolbar">
  <div class="stats" id="stats">Загрузка отметок...</div>
  <div class="filters">
    <button class="btn active" data-filter="all">Все</button>
    <button class="btn" data-filter="tck">ТЦК</button>
    <button class="btn" data-filter="checkpoint">Блокпосты</button>
    <button class="btn" id="refreshBtn">↻</button>
  </div>
</div>
<div class="map-wrap"><div id="map"></div></div>
<script>
const INITIAL_DATA = __INITIAL_DATA__;
const statsEl = document.getElementById("stats");

window.addEventListener("error", (e) => {
  if (statsEl && !window.__MAP_READY__) {
    statsEl.textContent = "Ошибка карты: " + (e.message || "неизвестно");
  }
});

try {
  const tg = window.Telegram && window.Telegram.WebApp;
  if (tg) { tg.ready(); tg.expand(); }
} catch (err) {}

if (typeof L === "undefined") {
  statsEl.textContent = "Не удалось загрузить библиотеку карты";
} else {
  const map = L.map("map", { zoomControl: true }).setView([46.4825, 30.7233], 12);
  L.tileLayer("/tiles/{z}/{x}/{y}.png", {
    maxZoom: 18,
    attribution: "&copy; OpenStreetMap"
  }).addTo(map);
  window.__MAP_READY__ = true;

  const layerGroup = L.layerGroup().addTo(map);
  let currentFilter = "all";
  let lastData = INITIAL_DATA;
  let initialFitted = false;

  function kindLabel(kind) {
    if (kind === "checkpoint") return "Блокпост";
    if (kind === "patrol") return "Патруль (ТЦК)";
    return "Микроавтобус (ТЦК)";
  }

  function escapeHtml(value) {
    return String(value || "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"
    })[ch]);
  }

  function renderMarkers() {
    if (!lastData) return;
    layerGroup.clearLayers();
    const radius = lastData.radius_m || 350;
    const center = lastData.center || { lat: 46.4825, lon: 30.7233 };
    const all = lastData.events || [];
    const filtered = all.filter((ev) => {
      if (currentFilter === "checkpoint") return ev.kind === "checkpoint";
      if (currentFilter === "tck") return ev.kind !== "checkpoint";
      return true;
    });

    const tckCount = all.filter((e) => e.kind !== "checkpoint").length;
    const bpCount = all.filter((e) => e.kind === "checkpoint").length;
    statsEl.textContent = "Отметок: " + filtered.length + " (ТЦК " + tckCount + ", БП " + bpCount + ")";

    const cityPoints = [];
    const allPoints = [];

    filtered.forEach((ev) => {
      const isBp = ev.kind === "checkpoint";
      const color = isBp ? "#7e22ce" : "#dc2626";
      L.circle([ev.lat, ev.lon], {
        radius: radius,
        color: color,
        weight: 1.5,
        opacity: 0.65,
        fillColor: color,
        fillOpacity: 0.16
      }).addTo(layerGroup);

      const html = isBp ? "<div class='marker-badge marker-bp'><span>Б</span></div>" : "<div class='marker-badge marker-tck'>Т</div>";
      const icon = L.divIcon({ className: "", html: html, iconSize: [26, 26], iconAnchor: [13, 13] });
      const popup = "<b>" + escapeHtml(kindLabel(ev.kind)) + "</b><br>" + escapeHtml(ev.place) + "<br><span style='color:#475569'>" + escapeHtml(ev.age_text) + "</span>";
      L.marker([ev.lat, ev.lon], { icon: icon }).bindPopup(popup).addTo(layerGroup);

      const pt = [ev.lat, ev.lon];
      allPoints.push(pt);
      const dLat = (ev.lat - center.lat) * 111.0;
      const dLon = (ev.lon - center.lon) * 76.0;
      if (Math.hypot(dLat, dLon) <= 14) cityPoints.push(pt);
    });

    if (!initialFitted && allPoints.length > 0) {
      const target = cityPoints.length >= 2 ? cityPoints : allPoints;
      map.fitBounds(L.latLngBounds(target).pad(0.12), { maxZoom: 14 });
      initialFitted = true;
    }
  }

  async function loadEvents() {
    try {
      const resp = await fetch("/api/events", { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      lastData = await resp.json();
      renderMarkers();
    } catch (err) {
      if (!lastData) statsEl.textContent = "Ошибка загрузки отметок";
    }
  }

  document.querySelectorAll(".btn[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".btn[data-filter]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentFilter = btn.dataset.filter;
      renderMarkers();
    });
  });

  document.getElementById("refreshBtn").addEventListener("click", loadEvents);
  window.addEventListener("resize", () => map.invalidateSize());
  setTimeout(() => map.invalidateSize(), 150);
  if (lastData) renderMarkers();
  loadEvents();
}
</script>
</body>
</html>""".replace("__INITIAL_DATA__", initial_json)
