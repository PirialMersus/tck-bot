"""Бот в Telegram: отвечает только владельцу (ALLOWED_USER_ID)."""
import re
import time
from urllib.parse import quote

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message

import config
from extract import normalize_place
from geo import geocode, sample_points
from routing import RouteError, build_route

router = Router()
router.message.filter(F.from_user.id == config.ALLOWED_USER_ID)

HELP = (
    "Как пользоваться:\n"
    "1) Пришли геопозицию (скрепка → Геопозиция) — это точка «откуда».\n"
    "2) Напиши, куда едешь: адрес или место. Или сразу «откуда -> куда».\n"
    "/events — что бот сейчас считает активными отметками.\n\n"
    "Отметки — это только то, что написали в чатах. Бот не видит свежее и не отличает ложное."
)

KIND_RU = {"van": "микроавтобус", "patrol": "патруль", "checkpoint": "блокпост"}


def _ago(ts: float) -> str:
    m = max(0, int((time.time() - ts) // 60))
    return f"{m} мин назад" if m < 60 else f"{m // 60} ч {m % 60} мин назад"


def _line(e) -> str:
    return f"• {_ago(e.ts)} — {e.place} ({KIND_RU.get(e.kind, e.kind)})"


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
    parts = re.split(r"\s*(?:->|→|=>)\s*", text, maxsplit=1)
    if len(parts) == 2:
        o, o_info = await _resolve(http, parts[0], cache)
        d, d_info = await _resolve(http, parts[1], cache)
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
            await message.answer("Сначала пришли геопозицию или напиши «откуда -> куда».")
            return
        d, d_info = await _resolve(http, text, cache)
        if not d:
            await message.answer(f"Не нашёл: {d_info}")
            return
        origin, dest = state["origin"], (d[0], d[1])

    try:
        res = await build_route(http, origin, dest, store.active())
    except RouteError as exc:
        await message.answer(str(exc))
        return

    r, b = res.route, res.baseline
    km, mins = r.distance_m / 1000, round(r.duration_s / 60)
    link = google_link(origin, dest, r.coords, with_waypoints=res.detoured)

    if not res.hits:
        head = f"Маршрут: {km:.1f} км, ~{mins} мин. На пути отметок нет."
    elif res.detoured and not res.still:
        extra = round((r.duration_s - b.duration_s) / 60)
        head = f"Объезд: {km:.1f} км, ~{mins} мин ({extra:+d} мин к прямому).\nОбхожу:\n" + "\n".join(_line(e) for e in res.hits)
    else:
        head = (
            f"⚠️ Полностью объехать не удалось: {km:.1f} км, ~{mins} мин.\nРядом с маршрутом отметки:\n"
            + "\n".join(_line(e) for e in (res.still or res.hits))
        )
    await message.answer(f"{head}\n\n{link}\n\nОтметки могли устареть или быть ложными.", disable_web_page_preview=True)
