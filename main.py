import asyncio
import logging
import os
import time

import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher
from telethon import TelegramClient, events
from telethon.sessions import StringSession

import bot as bot_module
import config
from extract import extract
from geo import geocode
from map_render import build_interactive_map_html, fetch_tile_bytes
from store import Event, Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("main")


def _format_age(ts: float, now: float) -> str:
    mins = max(0, int((now - ts) // 60))
    return f"{mins} мин назад" if mins < 60 else f"{mins // 60} ч {mins % 60} мин назад"


LEAFLET_ASSETS = {
    "leaflet.css": (
        "text/css",
        (
            "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css",
            "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css",
            "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
        ),
    ),
    "leaflet.js": (
        "application/javascript",
        (
            "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js",
            "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js",
            "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
        ),
    ),
}
_asset_cache: dict[str, bytes] = {}


def _events_payload(store: Store | None) -> dict:
    now = time.time()
    items = (
        store.active_overview(now)
        if store is not None and hasattr(store, "active_overview")
        else (store.active(now) if store is not None else [])
    )
    return {
        "updated_at": int(now),
        "radius_m": config.AVOID_RADIUS_M,
        "center": {"lat": config.CITY_LAT, "lon": config.CITY_LON},
        "events": [
            {
                "lat": ev.lat,
                "lon": ev.lon,
                "place": ev.place,
                "kind": ev.kind,
                "minutes_ago": max(0, int((now - ev.ts) // 60)),
                "age_text": _format_age(ev.ts, now),
            }
            for ev in items
        ],
    }


async def _fetch_leaflet_asset(http, name: str) -> bytes | None:
    if name in _asset_cache:
        return _asset_cache[name]
    spec = LEAFLET_ASSETS.get(name)
    if spec is None or http is None:
        return None
    for url in spec[1]:
        try:
            resp = await http.get(url, timeout=10)
            if resp.status_code == 200 and resp.content:
                _asset_cache[name] = resp.content
                return resp.content
        except Exception:
            continue
    return None


def create_web_app(store: Store | None = None, http=None) -> web.Application:
    app = web.Application()

    async def ok(_request):
        return web.Response(text="ok")

    async def interactive_map(_request):
        html = build_interactive_map_html(_events_payload(store))
        return web.Response(
            text=html,
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def api_events(_request):
        return web.json_response(_events_payload(store), headers={"Cache-Control": "no-store"})

    async def asset_handler(request):
        name = request.match_info.get("name", "")
        spec = LEAFLET_ASSETS.get(name)
        if spec is None:
            raise web.HTTPNotFound()
        data = await _fetch_leaflet_asset(http, name)
        if data is None:
            raise web.HTTPServiceUnavailable(text="Asset unavailable")
        return web.Response(
            body=data,
            content_type=spec[0],
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def tile_handler(request):
        try:
            z = int(request.match_info["z"])
            x = int(request.match_info["x"])
            y = int(request.match_info["y"])
        except (KeyError, ValueError):
            raise web.HTTPBadRequest()
        if not (0 <= z <= 19):
            raise web.HTTPBadRequest()
        raw = await fetch_tile_bytes(http, z, x, y)
        if raw is None:
            raise web.HTTPNotFound()
        return web.Response(
            body=raw,
            content_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    app.router.add_get("/map", interactive_map)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/assets/{name}", asset_handler)
    app.router.add_get("/tiles/{z}/{x}/{y}.png", tile_handler)
    return app


async def start_health_server(store: Store | None = None, http=None):
    app = create_web_app(store, http)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def process_group_message(text: str, msg_ts: float, store: Store, http, cache: dict, sem: asyncio.Semaphore):
    clean_text = (text or "").strip()
    if len(clean_text) < 4:
        return
    async with sem:
        items = await extract(clean_text)
    for it in items:
        pos = await geocode(http, it["place_normalized"], cache) or await geocode(http, it["place"], cache)
        if not pos:
            log.info("место не найдено")
            continue
        lat, lon, _ = pos
        if it["status"] == "cleared":
            log.info("снято отметок: %d", store.remove_near(lat, lon, 300))
            continue
        added = store.add(Event(msg_ts - it["minutes_ago"] * 60, lat, lon, it["place_normalized"], it["kind"]))
        log.info("отметка %s", "добавлена" if added else "обновлена/пропущена")


async def warmup_history(
    tg,
    groups: list[int],
    ttl_minutes: int,
    store: Store,
    http,
    cache: dict,
    sem: asyncio.Semaphore,
    limit_per_group: int = 80,
):
    cutoff = time.time() - ttl_minutes * 60
    collected = []
    for chat_id in groups:
        try:
            async for msg in tg.iter_messages(chat_id, limit=limit_per_group):
                if not msg.date:
                    continue
                ts = msg.date.timestamp()
                if ts < cutoff:
                    break
                text = (getattr(msg, "raw_text", None) or getattr(msg, "text", None) or "").strip()
                if len(text) >= 4:
                    collected.append((ts, text))
        except Exception as exc:
            log.warning("warmup_history error for %s: %s", chat_id, type(exc).__name__)

    collected.sort(key=lambda item: item[0])
    for ts, text in collected:
        await process_group_message(text, ts, store, http, cache, sem)
    log.info("прогрев истории завершён: сообщений=%d, активных отметок=%d", len(collected), len(store.active()))


async def main():
    if not config.GROUPS:
        raise SystemExit("В GROUPS нет ни одной группы. Запусти list_groups.py и впиши id.")

    http = httpx.AsyncClient()
    store = Store(config.TTL_MINUTES, checkpoint_ttl_minutes=90)
    cache: dict = {}
    sem = asyncio.Semaphore(3)
    user_origins: dict[int, tuple[float, float]] = {}
    known_users: set[int] = set()

    tg = TelegramClient(StringSession(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    await tg.connect()
    if not await tg.is_user_authorized():
        raise SystemExit("Сессия Telegram недействительна. Создай новую: python make_session.py")
    await tg.get_dialogs()
    await warmup_history(tg, config.GROUPS, max(config.TTL_MINUTES, 90), store, http, cache, sem)

    async def on_message(ev):
        await process_group_message(ev.raw_text or "", ev.message.date.timestamp(), store, http, cache, sem)

    tg.add_event_handler(on_message, events.NewMessage(chats=config.GROUPS, incoming=True))

    bot = Bot(config.BOT_TOKEN)
    await bot_module.setup_bot_ui(bot)
    dp = Dispatcher(
        store=store,
        http=http,
        cache=cache,
        user_origins=user_origins,
        known_users=known_users,
    )
    dp.include_router(bot_module.router)

    await start_health_server(store, http)
    log.info("запущено: слежу за %d групп(ами)", len(config.GROUPS))
    await asyncio.gather(tg.run_until_disconnected(), dp.start_polling(bot))


if __name__ == "__main__":
    asyncio.run(main())
