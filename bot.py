import re
import time
from urllib.parse import quote

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message

import config
from extract import extract_route_points, normalize_place
from geo import geocode, min_dist_to_polyline_m, sample_points
from map_render import render_route_map
from routing import RouteError, build_route

router = Router()
router.message.filter(F.from_user.id == config.ALLOWED_USER_ID)

HELP = (
    "Как пользоваться:\n"
    "1) Пришли геопозицию (скрепка → Геопозиция) — это точка «откуда».\n"
    "2) Напиши, куда едешь, или сразу маршрут в любом виде:\n"
    "   • Фонтанская дорога, 25Ж -> фитнес-стадиум\n"
    "   • Фонтанская дорога, 25Ж на фитнес-стадиум\n"
    "   • от Привоза до Аркадии\n"
    "/events — что бот сейчас считает активными отметками.\n\n"
    "В ответ бот пришлёт карту со схемой объезда, отметками ТЦК и блокпостов и ссылку на Google Maps.\n"
    "Отметки — это только то, что написали в чатах. Бот не видит свежее и не отличает ложное."
)

KIND_RU = {"van": "микроавтобус (ТЦК)", "patrol": "патруль (ТЦК)", "checkpoint": "блокпост"}
PREFIX_STOP_WORDS = {"тц", "жк", "бц", "ул", "пр", "пер", "пл", "ст", "мкр"}


def _ago(ts: float) -> str:
    m = max(0, int((time.time() - ts) // 60))
    return f"{m} мин назад" if m < 60 else f"{m // 60} ч {m % 60} мин назад"


def _line(e, coords=None) -> str:
    dist_info = ""
    if coords:
        dist_m = round(min_dist_to_polyline_m(e.lat, e.lon, coords))
        dist_info = f", ~{dist_m} м от пути"
    return f"• {_ago(e.ts)} — {e.place} ({KIND_RU.get(e.kind, e.kind)}{dist_info})"


def google_link(origin, dest, coords, with_waypoints: bool) -> str:
    url = (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={origin[0]:.5f},{origin[1]:.5f}&destination={dest[0]:.5f},{dest[1]:.5f}&travelmode=driving"
    )
    if with_waypoints:
        wps = sample_points(coords, 8)
        if wps:
            url += "&waypoints=" + quote("|".join(f"{a:.5f},{b:.5f}" for a, b in wps), safe=",")
    return url


def parse_route_parts(text: str) -> tuple[str, str] | None:
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return None

    arrow_parts = re.split(r"\s*(?:->|→|=>)\s*", cleaned, maxsplit=1)
    if len(arrow_parts) == 2 and arrow_parts[0] and arrow_parts[1]:
        return arrow_parts[0], arrow_parts[1]

    dash_parts = re.split(r"\s+[—–-]\s+", cleaned, maxsplit=1)
    if len(dash_parts) == 2 and dash_parts[0] and dash_parts[1]:
        return dash_parts[0], dash_parts[1]

    prep_match = re.match(r"^(?:от|с|со|из)\s+(.+?)\s+(?:до|на|в|во)\s+(.+)$", cleaned, flags=re.IGNORECASE)
    if prep_match:
        return prep_match.group(1).strip(), prep_match.group(2).strip()

    mid_match = re.match(r"^(.+?)\s+(?:на|до)\s+(.+)$", cleaned, flags=re.IGNORECASE)
    if mid_match:
        left = mid_match.group(1).strip()
        right = mid_match.group(2).strip()
        last_word = left.split()[-1].lower().strip(".,") if left.split() else ""
        if len(left) >= 4 and len(right) >= 2 and last_word not in PREFIX_STOP_WORDS:
            return left, right

    return None


@router.message(Command("start", "help"))
async def on_help(message: Message):
    await message.answer(HELP)


@router.message(Command("events"))
async def on_events(message: Message, store):
    items = store.active()
    if not items:
        await message.answer("Активных отметок нет.")
        return
    await message.answer("Сейчас учитываю:\n" + "\n".join(_line(e) for e in items))


@router.message(F.location)
async def on_location(message: Message, state):
    state["origin"] = (message.location.latitude, message.location.longitude)
    await message.answer("Точку «откуда» запомнил. Теперь напиши, куда едешь.")


async def _resolve(http, place: str, cache: dict) -> tuple[tuple | None, str]:
    pos = await geocode(http, place, cache)
    if pos:
        return pos, place
    normalized = await normalize_place(place)
    if normalized and normalized != place:
        pos = await geocode(http, normalized, cache)
        return pos, f"{place} -> {normalized}"
    return None, f"{place} (Gemini: '{normalized}')"


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, store, http, cache, state):
    text = message.text.strip()
    parsed = parse_route_parts(text)
    if parsed is None and not state.get("origin"):
        parsed = await extract_route_points(text)

    if parsed is not None:
        o, o_info = await _resolve(http, parsed[0], cache)
        d, d_info = await _resolve(http, parsed[1], cache)
        if not o or not d:
            missing = []
            if not o:
                missing.append(f"откуда: {o_info}")
            if not d:
                missing.append(f"куда: {d_info}")
            await message.answer("Не нашёл:\n• " + "\n• ".join(missing))
            return
        origin, dest = (o[0], o[1]), (d[0], d[1])
    else:
        if not state.get("origin"):
            await message.answer("Сначала пришли геопозицию или напиши «откуда -> куда» (или «откуда на куда»).")
            return
        d, d_info = await _resolve(http, text, cache)
        if not d:
            await message.answer(f"Не нашёл: {d_info}")
            return
        origin, dest = state["origin"], (d[0], d[1])

    await message.bot.send_chat_action(message.chat.id, "upload_photo")
    active_events = store.active()

    try:
        res = await build_route(http, origin, dest, active_events)
    except RouteError as exc:
        await message.answer(str(exc))
        return

    r, b = res.route, res.baseline
    km, mins = r.distance_m / 1000, round(r.duration_s / 60)
    link = google_link(origin, dest, r.coords, with_waypoints=res.detoured)

    if not res.hits:
        head = f"Условно безопасный проезд: {km:.1f} км, ~{mins} мин. На пути отметок нет."
    elif res.detoured and not res.still:
        extra = round((r.duration_s - b.duration_s) / 60)
        head = (
            f"Условно безопасный объезд: {km:.1f} км, ~{mins} мин ({extra:+d} мин к прямому).\n"
            "Обхожу:\n" + "\n".join(_line(e) for e in res.hits)
        )
    elif res.detoured and res.still:
        extra = round((r.duration_s - b.duration_s) / 60)
        bypassed = [e for e in res.hits if e not in res.still]
        parts = [f"⚠️ Частичный объезд: {km:.1f} км, ~{mins} мин ({extra:+d} мин к прямому)."]
        if bypassed:
            parts.append("Обошёл:\n" + "\n".join(_line(e) for e in bypassed))
        parts.append("Рядом с объездом:\n" + "\n".join(_line(e, r.coords) for e in res.still))
        head = "\n".join(parts)
    else:
        head = (
            f"⚠️ Полностью объехать не удалось: {km:.1f} км, ~{mins} мин.\nРядом с маршрутом отметки:\n"
            + "\n".join(_line(e, r.coords) for e in (res.still or res.hits))
        )

    body = f"{head}\n\n{link}\n\nОтметки могли устареть или быть ложными."
    map_png = await render_route_map(http, origin, dest, res, active_events, config.AVOID_RADIUS_M)

    if map_png:
        photo = BufferedInputFile(map_png, filename="route.png")
        if len(body) <= 1024:
            await message.answer_photo(photo=photo, caption=body)
        else:
            short_caption = head[:1000] + ("..." if len(head) > 1000 else "")
            await message.answer_photo(photo=photo, caption=short_caption)
            await message.answer(body, disable_web_page_preview=True)
    else:
        await message.answer(body, disable_web_page_preview=True)
