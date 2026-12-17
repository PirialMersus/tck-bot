import asyncio
import io
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict
from functools import lru_cache

from PIL import Image, ImageDraw, ImageEnhance, ImageFont

from geo import haversine_m, min_dist_to_polyline_m

log = logging.getLogger("map_render")

TILE_SIZE = 256
MAP_WIDTH = 1200
MAP_HEIGHT = 900
TILE_URLS = (
    "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    "https://a.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png",
)
TILE_HEADERS = {"User-Agent": "OdesaRouteBot/2.0 (personal-telegram-bot)"}
EARTH_CIRCUMFERENCE_M = 40075016.686
TILE_CACHE_TTL_S = 3600.0
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "map.html")

_tile_cache: OrderedDict[tuple[int, int, int], tuple[bytes, float]] = OrderedDict()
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


@lru_cache(maxsize=24)
def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = FONT_CANDIDATES_BOLD if bold else FONT_CANDIDATES_REGULAR
    for path in candidates:
        try:
            font = ImageFont.truetype(path, size=size)
            if font.getmask("ТЦКБП123").size[0] > 0:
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

    usable_w = MAP_WIDTH - 140
    usable_h = MAP_HEIGHT - 230

    for z in range(max_zoom, 10, -1):
        x1, y1 = _lat_lon_to_world_px(max_lat, min_lon, z)
        x2, y2 = _lat_lon_to_world_px(min_lat, max_lon, z)
        if (x2 - x1) <= usable_w and (y2 - y1) <= usable_h:
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0 - 6.0
            return z, cx, cy

    z = 10
    x1, y1 = _lat_lon_to_world_px(max_lat, min_lon, z)
    x2, y2 = _lat_lon_to_world_px(min_lat, max_lon, z)
    return z, (x1 + x2) / 2.0, (y1 + y2) / 2.0 - 6.0


async def fetch_tile_bytes(http, z: int, x: int, y: int) -> bytes | None:
    if http is None:
        return None
    n = 1 << z
    wrapped_x = x % n
    if y < 0 or y >= n:
        return None
    key = (z, wrapped_x, y)
    now = time.monotonic()
    cached = _tile_cache.get(key)
    if cached is not None:
        raw_bytes, expires_at = cached
        if expires_at >= now:
            _tile_cache.move_to_end(key)
            return raw_bytes
        _tile_cache.pop(key, None)

    async with _tile_sem:
        for template in TILE_URLS:
            url = template.format(z=z, x=wrapped_x, y=y)
            try:
                resp = await http.get(url, headers=TILE_HEADERS, timeout=10)
                if resp.status_code == 200 and resp.content:
                    _tile_cache[key] = (resp.content, time.monotonic() + TILE_CACHE_TTL_S)
                    _tile_cache.move_to_end(key)
                    while len(_tile_cache) > 512:
                        _tile_cache.popitem(last=False)
                    return resp.content
            except Exception:
                continue
    return None


def _decode_tile_sync(raw: bytes) -> Image.Image:
    return Image.open(io.BytesIO(raw)).convert("RGBA")


async def _fetch_tile(http, z: int, x: int, y: int) -> Image.Image | None:
    raw = await fetch_tile_bytes(http, z, x, y)
    if raw is None:
        return None
    try:
        return await asyncio.to_thread(_decode_tile_sync, raw)
    except Exception:
        n = 1 << z
        _tile_cache.pop((z, x % n, y), None)
        return None


def _compose_basemap_sync(coords: list[tuple[int, int]], tiles: list[Image.Image | None], top_left_wx: float, top_left_wy: float) -> Image.Image:
    canvas = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (236, 239, 244, 255))
    for (tx, ty), tile_img in zip(coords, tiles):
        if tile_img is None:
            continue
        px = int(round(tx * TILE_SIZE - top_left_wx))
        py = int(round(ty * TILE_SIZE - top_left_wy))
        canvas.alpha_composite(tile_img, dest=(px, py))
    muted_rgb = ImageEnhance.Color(canvas.convert("RGB")).enhance(0.45)
    soft_rgb = Image.blend(muted_rgb, Image.new("RGB", canvas.size, (248, 250, 252)), 0.18)
    return soft_rgb.convert("RGBA")


async def _build_basemap(http, zoom: int, top_left_wx: float, top_left_wy: float) -> Image.Image | None:
    tx_start = int(math.floor(top_left_wx / TILE_SIZE))
    ty_start = int(math.floor(top_left_wy / TILE_SIZE))
    tx_end = int(math.floor((top_left_wx + MAP_WIDTH) / TILE_SIZE))
    ty_end = int(math.floor((top_left_wy + MAP_HEIGHT) / TILE_SIZE))

    coords = [(tx, ty) for ty in range(ty_start, ty_end + 1) for tx in range(tx_start, tx_end + 1)]
    tiles = await asyncio.gather(*(_fetch_tile(http, zoom, tx, ty) for tx, ty in coords))
    if not any(t is not None for t in tiles):
        return None
    return await asyncio.to_thread(_compose_basemap_sync, coords, list(tiles), top_left_wx, top_left_wy)


def _draw_dashed_polyline(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], color, width: int, dash_px: float = 14.0, gap_px: float = 10.0):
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


def _draw_route_arrows(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], spacing_px: float = 145.0):
    if len(pts) < 2:
        return
    total_len = sum(math.hypot(x2 - x1, y2 - y1) for (x1, y1), (x2, y2) in zip(pts, pts[1:]))
    if total_len < 110.0:
        return
    dist_since = spacing_px * 0.5
    covered = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        dx = x2 - x1
        dy = y2 - y1
        seg_len = math.hypot(dx, dy)
        if seg_len < 1.0:
            continue
        ux, uy = dx / seg_len, dy / seg_len
        pos = 0.0
        while pos + (spacing_px - dist_since) <= seg_len:
            step = spacing_px - dist_since
            pos += step
            abs_pos = covered + pos
            if 48.0 <= abs_pos <= total_len - 48.0:
                ax = x1 + ux * pos
                ay = y1 + uy * pos
                if 108.0 <= ay <= MAP_HEIGHT - 98.0:
                    nx, ny = -uy, ux
                    tip = (ax + ux * 6.5, ay + uy * 6.5)
                    left = (ax - ux * 4.5 + nx * 5.2, ay - uy * 4.5 + ny * 5.2)
                    right = (ax - ux * 4.5 - nx * 5.2, ay - uy * 4.5 - ny * 5.2)
                    draw.line([left, tip, right], fill=(255, 255, 255, 245), width=3)
            dist_since = 0.0
        dist_since += seg_len - pos
        covered += seg_len


def _draw_solid_route(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], fill_color, outline_color):
    if len(pts) < 2:
        return
    draw.line(pts, fill=outline_color, width=13, joint="curve")
    draw.line(pts, fill=fill_color, width=8, joint="curve")
    for x, y in (pts[0], pts[-1]):
        draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=fill_color)
    _draw_route_arrows(draw, pts)


def _short_place(place: str, limit: int = 24) -> str:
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


def _freshness_scale(ts: float, now: float) -> tuple[float, bool]:
    mins = max(0.0, (now - ts) / 60.0)
    if mins <= 15.0:
        return 1.0, True
    if mins <= 40.0:
        return 0.86, False
    return 0.56, False


def _scale_alpha(rgba: tuple[int, int, int, int], scale: float, min_alpha: int = 28) -> tuple[int, int, int, int]:
    return (rgba[0], rgba[1], rgba[2], max(min_alpha, min(255, int(round(rgba[3] * scale)))))


def _event_palette(kind: str) -> tuple[tuple[int, int, int], tuple[int, int, int], str]:
    if kind == "checkpoint":
        return (126, 34, 206), (59, 7, 100), "Б"
    if kind == "patrol":
        return (234, 88, 12), (124, 45, 18), "П"
    return (220, 38, 38), (127, 29, 29), "Т"


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int], margin: int = 6) -> bool:
    return not (a[2] + margin <= b[0] or b[2] + margin <= a[0] or a[3] + margin <= b[1] or b[3] + margin <= a[1])


def _overlap_area(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(0, w) * max(0, h) if w > 0 and h > 0 else 0


def _place_pill_label(
    draw: ImageDraw.ImageDraw,
    anchor_x: float,
    anchor_y: float,
    text: str,
    font,
    bg_color,
    occupied: list[tuple[int, int, int, int]],
    bottom_margin: int = 96,
    allow_overlap: bool = False,
    max_overlap_area: int | None = None,
) -> bool:
    """Нарисовать плашку с подписью около точки; вернуть, удалось ли.

    Кандидаты — ближние позиции вокруг точки плюс кольца на большем
    расстоянии: в плотной застройке меток плашка может лечь далеко,
    тогда её связывает с точкой лидер-линия. Выбирается позиция с
    минимальным суммарным перекрытием занятых боксов (при равенстве —
    ближайшая). При allow_overlap плашка рисуется в любом случае,
    если не задан max_overlap_area — тогда подпись пропускается,
    когда даже лучшая позиция перекрывает занятое сильнее порога
    (середина между «подписи у всех, но кашей» и «чисто, но одними
    номерками»: на обзорной карте порог разрешает лёгкие касания).
    """
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x, pad_y = 8, 5
    bw = tw + pad_x * 2
    bh = th + pad_y * 2

    candidates = [
        (anchor_x - bw / 2, anchor_y + 25),
        (anchor_x - bw / 2, anchor_y - 25 - bh),
        (anchor_x + 25, anchor_y - bh / 2),
        (anchor_x - 25 - bw, anchor_y - bh / 2),
        (anchor_x + 21, anchor_y + 21),
        (anchor_x - 21 - bw, anchor_y + 21),
        (anchor_x + 21, anchor_y - 21 - bh),
        (anchor_x - 21 - bw, anchor_y - 21 - bh),
    ]
    for dist in (72, 112, 158, 210, 268):
        for angle_deg in (0, 45, 90, 135, 180, 225, 270, 315):
            rad = math.radians(angle_deg)
            candidates.append(
                (
                    anchor_x + dist * math.cos(rad) - bw / 2,
                    anchor_y + dist * math.sin(rad) - bh / 2,
                )
            )

    chosen_box = None
    chosen_overlap = 0
    best_score = None
    for cx, cy in candidates:
        x1 = max(14, min(MAP_WIDTH - bw - 14, int(round(cx))))
        y1 = max(112, min(MAP_HEIGHT - bh - bottom_margin, int(round(cy))))
        rect = (x1, y1, x1 + bw, y1 + bh)
        overlap = sum(_overlap_area(rect, occ) for occ in occupied)
        center_dist = math.hypot(x1 + bw / 2 - anchor_x, y1 + bh / 2 - anchor_y)
        score = overlap * 10.0 + center_dist
        if best_score is None or score < best_score:
            best_score = score
            chosen_box = rect
            chosen_overlap = overlap

    if chosen_box is None or (chosen_overlap > 0 and not allow_overlap):
        return False
    if max_overlap_area is not None and chosen_overlap > max_overlap_area:
        return False

    occupied.append(chosen_box)
    x1, y1, x2, y2 = chosen_box
    gap_x = max(x1 - anchor_x, 0, anchor_x - x2)
    gap_y = max(y1 - anchor_y, 0, anchor_y - y2)
    if math.hypot(gap_x, gap_y) > 34:
        near_x = min(max(anchor_x, x1), x2)
        near_y = min(max(anchor_y, y1), y2)
        draw.line([(anchor_x, anchor_y), (near_x, near_y)], fill=(255, 255, 255, 190), width=4)
        draw.line([(anchor_x, anchor_y), (near_x, near_y)], fill=(15, 23, 42, 170), width=2)
    draw.rounded_rectangle((x1, y1, x2, y2), radius=8, fill=bg_color, outline=(255, 255, 255, 235), width=2)
    draw.text((x1 + pad_x - bbox[0], y1 + pad_y - bbox[1]), text, font=font, fill=(255, 255, 255, 255))
    return True


def _draw_endpoint_marker(draw: ImageDraw.ImageDraw, x: float, y: float, letter: str, fill_color, font):
    r = 20
    draw.ellipse((x - r - 3, y - r - 3, x + r + 3, y + r + 3), fill=(255, 255, 255, 248))
    draw.ellipse((x - r, y - r, x + r, y + r), fill=fill_color, outline=(15, 23, 42, 240), width=2)
    bbox = draw.textbbox((0, 0), letter, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((x - tw / 2 - bbox[0], y - th / 2 - bbox[1]), letter, font=font, fill=(255, 255, 255, 255))


def _draw_event_marker(draw: ImageDraw.ImageDraw, x: float, y: float, kind: str, symbol_font, code_override: str | None = None, alpha_scale: float = 1.0, is_fresh: bool = False):
    base_rgb, edge_rgb, default_code = _event_palette(kind)
    code = code_override or default_code
    alpha = max(145, min(255, int(round(250 * alpha_scale))))
    fill_rgba = (*base_rgb, alpha)
    edge_rgba = (*edge_rgb, alpha)
    white_rgba = (255, 255, 255, max(180, alpha))

    if kind == "checkpoint":
        r = 18
        if is_fresh:
            ring_r = r + 6
            draw.polygon([(x, y - ring_r), (x + ring_r, y), (x, y + ring_r), (x - ring_r, y)], outline=(*base_rgb, 190), width=2)
        outer = [(x, y - r - 3), (x + r + 3, y), (x, y + r + 3), (x - r - 3, y)]
        inner = [(x, y - r), (x + r, y), (x, y + r), (x - r, y)]
        draw.polygon(outer, fill=white_rgba)
        draw.polygon(inner, fill=fill_rgba, outline=edge_rgba, width=2)
    else:
        r = 17
        if is_fresh:
            ring_r = r + 5
            draw.ellipse((x - ring_r, y - ring_r, x + ring_r, y + ring_r), outline=(*base_rgb, 190), width=2)
        draw.ellipse((x - r - 3, y - r - 3, x + r + 3, y + r + 3), fill=white_rgba)
        draw.ellipse((x - r, y - r, x + r, y + r), fill=fill_rgba, outline=edge_rgba, width=2)

    bbox = draw.textbbox((0, 0), code, font=symbol_font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((x - tw / 2 - bbox[0], y - th / 2 - bbox[1]), code, font=symbol_font, fill=(255, 255, 255, 255))


def _measure_legend_rows(draw: ImageDraw.ImageDraw, items: list[dict], legend_font, max_width: int) -> list[list[dict]]:
    rows: list[list[dict]] = []
    cur_row: list[dict] = []
    cur_w = 0
    gap = 22
    for item in items:
        text_w = int(draw.textlength(item["label"], font=legend_font))
        item_w = item["icon_w"] + 8 + text_w
        item_copy = {**item, "width": item_w}
        if cur_row and cur_w + gap + item_w > max_width:
            rows.append(cur_row)
            cur_row = [item_copy]
            cur_w = item_w
        else:
            if cur_row:
                cur_w += gap
            cur_row.append(item_copy)
            cur_w += item_w
    if cur_row:
        rows.append(cur_row)
    return rows


def _draw_legend_item_icon(draw: ImageDraw.ImageDraw, kind: str, x: float, cy: float, color=None):
    if kind == "line":
        draw.line([(x, cy), (x + 26, cy)], fill=color, width=6)
    elif kind == "dashed":
        _draw_dashed_polyline(draw, [(x, cy), (x + 28, cy)], color, width=4, dash_px=7, gap_px=5)
    elif kind == "van":
        draw.ellipse((x, cy - 8, x + 16, cy + 8), fill=(220, 38, 38, 255), outline=(255, 255, 255, 240), width=2)
    elif kind == "patrol":
        draw.ellipse((x, cy - 8, x + 16, cy + 8), fill=(234, 88, 12, 255), outline=(255, 255, 255, 240), width=2)
    elif kind == "checkpoint":
        cx = x + 9
        draw.polygon([(cx, cy - 9), (cx + 9, cy), (cx, cy + 9), (cx - 9, cy)], fill=(126, 34, 206, 255), outline=(255, 255, 255, 240), width=2)


def _draw_hud_chrome(draw: ImageDraw.ImageDraw, status_title: str, detail: str, accent, legend_items: list[dict]):
    title_font = _load_font(24, bold=True)
    sub_font = _load_font(16, bold=False)
    legend_font = _load_font(16, bold=False)

    draw.rounded_rectangle((14, 12, MAP_WIDTH - 14, 96), radius=14, fill=(15, 23, 42, 224))
    draw.rounded_rectangle((14, 12, 24, 96), radius=5, fill=accent)
    draw.text((38, 22), status_title, font=title_font, fill=(255, 255, 255, 255))
    draw.text((38, 56), detail, font=sub_font, fill=(203, 213, 225, 255))

    rows = _measure_legend_rows(draw, legend_items, legend_font, MAP_WIDTH - 64)
    row_h = 28
    bar_h = max(48, len(rows) * row_h + 18)
    bar_y1 = MAP_HEIGHT - 12 - bar_h
    draw.rounded_rectangle((14, bar_y1, MAP_WIDTH - 14, MAP_HEIGHT - 12), radius=12, fill=(15, 23, 42, 224))

    for row_idx, row in enumerate(rows):
        cy = bar_y1 + 11 + row_idx * row_h + row_h / 2
        cursor_x = 30
        for item in row:
            _draw_legend_item_icon(draw, item["icon"], cursor_x, cy, item.get("color"))
            cursor_x += item["icon_w"] + 8
            draw.text((cursor_x, cy - 9), item["label"], font=legend_font, fill=(241, 245, 249, 255))
            cursor_x += item["width"] - item["icon_w"] - 8 + 22


def _event_legend_items() -> list[dict]:
    return [
        {"icon": "van", "icon_w": 18, "label": "Т: Бус ТЦК"},
        {"icon": "patrol", "icon_w": 18, "label": "П: Патруль ТЦК"},
        {"icon": "checkpoint", "icon_w": 18, "label": "Б: Блокпост"},
    ]


def _draw_hud(overlay: Image.Image, result, visible_events: list):
    draw = ImageDraw.Draw(overlay)
    km = result.route.distance_m / 1000.0
    mins = round(result.route.duration_s / 60.0)
    if not result.hits:
        status_title = "НА ПУТИ ОТМЕТОК НЕТ"
        accent = (34, 197, 94, 255)
        detail = f"{km:.1f} км • ~{mins} мин"
    elif result.detoured and not result.still:
        extra = round((result.route.duration_s - result.baseline.duration_s) / 60.0)
        status_title = "ОБЪЕЗД НАЙДЕН"
        accent = (34, 197, 94, 255)
        detail = f"Опасные точки обойдены • {km:.1f} км • ~{mins} мин ({extra:+d} мин)"
    elif result.detoured and result.still:
        extra = round((result.route.duration_s - result.baseline.duration_s) / 60.0)
        status_title = "ЧАСТИЧНЫЙ ОБЪЕЗД"
        accent = (245, 158, 11, 255)
        detail = f"Рядом осталось: {len(result.still)} отм. • {km:.1f} км • ~{mins} мин ({extra:+d} мин)"
    else:
        status_title = "ОБЪЕЗД НЕ НАЙДЕН"
        accent = (239, 68, 68, 255)
        count_risk = len(result.still or result.hits)
        detail = f"Рядом с путём: {count_risk} отм. • {km:.1f} км • ~{mins} мин"

    tck_count = sum(1 for e in visible_events if e.kind != "checkpoint")
    cp_count = sum(1 for e in visible_events if e.kind == "checkpoint")
    if tck_count or cp_count:
        detail += f" • На карте: ТЦК {tck_count}, БП {cp_count}"

    route_color = (22, 163, 74, 255) if not result.still else (217, 119, 6, 255)
    route_label = "Маршрут объезда" if not result.still else "Маршрут с риском"
    legend_items = [{"icon": "line", "icon_w": 28, "color": route_color, "label": route_label}]
    if result.detoured:
        legend_items.append({"icon": "dashed", "icon_w": 30, "color": (239, 68, 68, 240), "label": "Прямой (опасный)"})
    legend_items.extend(_event_legend_items())

    _draw_hud_chrome(draw, status_title, detail, accent, legend_items)


def _events_hud_detail(events: list, visible_count: int, now: float | None = None) -> str:
    # Порядок важен: сначала всего и разбивка по типам, потом сколько
    # попало на карту, и только в конце — сколько из всех свежих.
    # Прежний вид «Показано X из Y • Свежих…» читался как «все показанное
    # свежее», хотя свежесть <15м — лишь подмножество всех активных.
    cur = now if now is not None else time.time()
    tck_count = sum(1 for e in events if e.kind != "checkpoint")
    cp_count = sum(1 for e in events if e.kind == "checkpoint")
    fresh_count = sum(1 for e in events if (cur - e.ts) <= 15 * 60)
    return (
        f"Активных всего: {len(events)} (ТЦК: {tck_count}, БП: {cp_count})"
        f" • на карте: {visible_count} • из них свежих (<15 мин): {fresh_count}"
    )


def _draw_events_hud(overlay: Image.Image, events: list, visible_events: list):
    draw = ImageDraw.Draw(overlay)
    detail = _events_hud_detail(events, len(visible_events))
    _draw_hud_chrome(draw, "АКТИВНЫЕ ОТМЕТКИ НА КАРТЕ", detail, (59, 130, 246, 255), _event_legend_items())


def _draw_detour_time_badge(draw: ImageDraw.ImageDraw, main_pts: list[tuple[float, float]], base_pts: list[tuple[float, float]], result, occupied: list[tuple[int, int, int, int]]):
    if not result.detoured or len(main_pts) < 4 or len(base_pts) < 2:
        return
    best_pt = None
    best_dist = 0.0
    sample_base = base_pts[:: max(1, len(base_pts) // 25)]
    for x, y in main_pts[2:-2]:
        if not (130 <= x <= MAP_WIDTH - 130 and 130 <= y <= MAP_HEIGHT - 120):
            continue
        d = min(math.hypot(x - bx, y - by) for bx, by in sample_base)
        if d > best_dist:
            best_dist = d
            best_pt = (x, y)
    if best_pt is None or best_dist < 22.0:
        return
    extra = round((result.route.duration_s - result.baseline.duration_s) / 60.0)
    text = f"Объезд {extra:+d} мин" if extra != 0 else "Чистый объезд"
    bg = (21, 128, 61, 240) if not result.still else (180, 83, 9, 240)
    font = _load_font(15, bold=True)
    _place_pill_label(draw, best_pt[0], best_pt[1], text, font, bg, occupied, bottom_margin=96)


def _composite_event_zones(base: Image.Image, events, to_px, zoom: int, radius_m: float, now: float):
    zones_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
    zones_draw = ImageDraw.Draw(zones_layer)
    visible_events = []
    for ev in events:
        ex, ey = to_px(ev.lat, ev.lon)
        if -60 <= ex <= MAP_WIDTH + 60 and -60 <= ey <= MAP_HEIGHT + 60:
            visible_events.append((ev, ex, ey))
            r_px = max(20.0, min(145.0, _meters_to_px(radius_m, ev.lat, zoom)))
            scale, is_fresh = _freshness_scale(ev.ts, now)
            base_rgb, _, _ = _event_palette(ev.kind)
            fill_rgba = _scale_alpha((*base_rgb, 52 if is_fresh else 42), scale, min_alpha=18)
            edge_rgba = _scale_alpha((*base_rgb, 185 if is_fresh else 155), scale, min_alpha=75)
            zones_draw.ellipse((ex - r_px, ey - r_px, ex + r_px, ey + r_px), fill=fill_rgba, outline=edge_rgba, width=3 if is_fresh else 2)
    return Image.alpha_composite(base, zones_layer), visible_events


def _draw_event_markers_and_labels(
    markers_draw: ImageDraw.ImageDraw,
    visible_events: list,
    occupied: list,
    symbol_font,
    label_font,
    now: float,
    label_limit: int | None = 12,
    numbered: bool = False,
    show_age: bool = True,
    place_limit: int = 24,
    label_prefix_number: bool = True,
    max_overlap_area: int | None = None,
):
    for _, ex, ey in visible_events:
        occupied.append((int(ex - 20), int(ey - 20), int(ex + 20), int(ey + 20)))
    for idx, (ev, ex, ey) in enumerate(visible_events, start=1):
        scale, is_fresh = _freshness_scale(ev.ts, now)
        code_override = str(idx) if numbered and idx <= 99 else None
        _draw_event_marker(markers_draw, ex, ey, ev.kind, symbol_font, code_override=code_override, alpha_scale=scale, is_fresh=is_fresh)
    selected = visible_events if label_limit is None else visible_events[:label_limit]
    # Самые «зажатые» метки (вокруг много соседей) размечаем первыми,
    # пока вокруг них ещё есть свободные места.
    label_order = []
    for idx, (ev, ex, ey) in enumerate(selected, start=1):
        neighbors = sum(
            1
            for _ev2, ex2, ey2 in visible_events
            if (ex2, ey2) != (ex, ey) and math.hypot(ex2 - ex, ey2 - ey) < 140
        )
        label_order.append((-neighbors, idx, ev, ex, ey))
    label_order.sort(key=lambda item: (item[0], item[1]))

    for _neg_neighbors, idx, ev, ex, ey in label_order:
        scale, _ = _freshness_scale(ev.ts, now)
        tag = "БП" if ev.kind == "checkpoint" else ("Патруль ТЦК" if ev.kind == "patrol" else "ТЦК")
        base_rgb, _, _ = _event_palette(ev.kind)
        bg = _scale_alpha((*base_rgb, 232), max(0.72, scale), min_alpha=165)
        conf_suffix = f" ×{ev.confirmations}" if getattr(ev, "confirmations", 1) > 1 else ""
        age_part = f" ({_age_label(ev.ts, now)}{conf_suffix})" if show_age else conf_suffix
        prefix = f"{idx}. " if numbered and label_prefix_number else ("" if numbered else f"{tag}: ")
        text = f"{prefix}{_short_place(ev.place, limit=place_limit)}{age_part}"
        _place_pill_label(
            markers_draw,
            ex,
            ey,
            text,
            label_font,
            bg,
            occupied,
            allow_overlap=True,
            max_overlap_area=max_overlap_area,
        )


def _encode_jpeg(base: Image.Image, overlay: Image.Image) -> bytes:
    final_img = Image.alpha_composite(base, overlay).convert("RGB")
    out = io.BytesIO()
    final_img.save(out, format="JPEG", quality=88, optimize=True)
    return out.getvalue()


def _compose_route_map_sync(
    base: Image.Image,
    origin,
    dest,
    result,
    events: list,
    radius_m: float,
    zoom: int,
    top_left_wx: float,
    top_left_wy: float,
) -> bytes:
    def to_px(lat: float, lon: float) -> tuple[float, float]:
        wx, wy = _lat_lon_to_world_px(lat, lon, zoom)
        return wx - top_left_wx, wy - top_left_wy

    now = time.time()
    base, visible_events = _composite_event_zones(base, events, to_px, zoom, radius_m, now)

    routes_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
    routes_draw = ImageDraw.Draw(routes_layer)

    base_pts = []
    if result.detoured and len(result.baseline.coords) >= 2:
        base_pts = [to_px(lat, lon) for lon, lat in result.baseline.coords]
        _draw_dashed_polyline(routes_draw, base_pts, (220, 38, 38, 210), width=5)

    main_pts = [to_px(lat, lon) for lon, lat in result.route.coords]
    if not result.still:
        _draw_solid_route(routes_draw, main_pts, (22, 163, 74, 248), (255, 255, 255, 245))
    else:
        _draw_solid_route(routes_draw, main_pts, (217, 119, 6, 248), (255, 255, 255, 245))

    base = Image.alpha_composite(base, routes_layer)

    markers_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
    markers_draw = ImageDraw.Draw(markers_layer)
    symbol_font = _load_font(17, bold=True)
    endpoint_font = _load_font(19, bold=True)
    label_font = _load_font(15, bold=True)

    ax, ay = to_px(origin[0], origin[1])
    bx, by = to_px(dest[0], dest[1])
    occupied = [
        (int(ax - 22), int(ay - 22), int(ax + 22), int(ay + 22)),
        (int(bx - 22), int(by - 22), int(bx + 22), int(by + 22)),
    ]
    # Подписей улиц у меток нет и здесь: подробные плашки на маршрутной
    # картинке дают кашу поверх линии. Остаются зоны, буквы типов
    # на метках и бейдж объезда ниже.
    _draw_event_markers_and_labels(markers_draw, visible_events, occupied, symbol_font, label_font, now, label_limit=0, numbered=False)
    _draw_detour_time_badge(markers_draw, main_pts, base_pts, result, occupied)

    _draw_endpoint_marker(markers_draw, ax, ay, "А", (37, 99, 235, 255), endpoint_font)
    _draw_endpoint_marker(markers_draw, bx, by, "Б", (15, 23, 42, 255), endpoint_font)

    _draw_hud(markers_layer, result, [ev for ev, _, _ in visible_events])
    return _encode_jpeg(base, markers_layer)


async def render_route_map(http, origin, dest, result, events, radius_m: float) -> bytes | None:
    try:
        points = _select_focus_points(origin, dest, result, events, radius_m)
        zoom, center_wx, center_wy = _choose_zoom_and_center(points)
        top_left_wx = center_wx - MAP_WIDTH / 2.0
        top_left_wy = center_wy - MAP_HEIGHT / 2.0

        base = await _build_basemap(http, zoom, top_left_wx, top_left_wy)
        if base is None:
            return None

        return await asyncio.to_thread(
            _compose_route_map_sync,
            base,
            origin,
            dest,
            result,
            list(events),
            radius_m,
            zoom,
            top_left_wx,
            top_left_wy,
        )
    except Exception as exc:
        log.warning("render_route_map failed: %s: %s", type(exc).__name__, exc)
        return None


def _is_generic_city_place(place: str) -> bool:
    clean = " ".join((place or "").strip().lower().split())
    return clean in {"одеса", "одесса", "чорноморськ", "черноморск", "южне", "южный"}


def prepare_overview_events(events: list, city_center: tuple[float, float] | None):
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


_prepare_overview_events = prepare_overview_events


def _compose_events_map_sync(
    base: Image.Image,
    all_events: list,
    map_events: list,
    radius_m: float,
    zoom: int,
    top_left_wx: float,
    top_left_wy: float,
) -> bytes:
    def to_px(lat: float, lon: float) -> tuple[float, float]:
        wx, wy = _lat_lon_to_world_px(lat, lon, zoom)
        return wx - top_left_wx, wy - top_left_wy

    now = time.time()
    base, visible_events = _composite_event_zones(base, map_events, to_px, zoom, radius_m, now)

    markers_layer = Image.new("RGBA", (MAP_WIDTH, MAP_HEIGHT), (0, 0, 0, 0))
    markers_draw = ImageDraw.Draw(markers_layer)
    symbol_font = _load_font(18, bold=True)
    label_font = _load_font(16, bold=True)
    # Подписей улиц на обзорной картинке намеренно нет: на живой
    # подложке они дают кашу. Только номерные метки; улицы — в
    # текстовом списке под картой и на интерактивной карте.
    _draw_event_markers_and_labels(
        markers_draw,
        visible_events,
        [],
        symbol_font,
        label_font,
        now,
        label_limit=0,
        numbered=True,
    )

    _draw_events_hud(markers_layer, all_events, [ev for ev, _, _ in visible_events])
    return _encode_jpeg(base, markers_layer)


async def render_events_map(
    http,
    events,
    radius_m: float,
    city_center: tuple[float, float] | None = None,
) -> bytes | None:
    if not events or http is None:
        return None
    try:
        all_events = list(events)
        map_events, points = prepare_overview_events(all_events, city_center)
        zoom, center_wx, center_wy = _choose_zoom_and_center(points, max_zoom=14)
        top_left_wx = center_wx - MAP_WIDTH / 2.0
        top_left_wy = center_wy - MAP_HEIGHT / 2.0

        base = await _build_basemap(http, zoom, top_left_wx, top_left_wy)
        if base is None:
            return None

        return await asyncio.to_thread(
            _compose_events_map_sync,
            base,
            all_events,
            map_events,
            radius_m,
            zoom,
            top_left_wx,
            top_left_wy,
        )
    except Exception as exc:
        log.warning("render_events_map failed: %s: %s", type(exc).__name__, exc)
        return None


@lru_cache(maxsize=1)
def _load_map_template() -> str:
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as fh:
        return fh.read()


def build_interactive_map_html(initial_payload: dict | None = None) -> str:
    initial_json = json.dumps(initial_payload, ensure_ascii=False).replace("</", "<\\/") if initial_payload is not None else "null"
    return _load_map_template().replace("__INITIAL_DATA__", initial_json)
