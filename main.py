import asyncio
import base64
import copy
import hashlib
import html
import inspect
import json
import logging
import os
import time
from collections import OrderedDict
from types import SimpleNamespace
from urllib.parse import parse_qsl

import httpx
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient, events
from telethon.sessions import StringSession

import bot as bot_module
import config
import extract as extract_module
from extract import (
    classify_reply_action,
    extract,
    extract_batch,
    normalize_place,
    should_analyze_message,
)
from geo import (
    GeocodeMemoryCache,
    geocode,
    geocode_detailed,
    min_dist_to_polyline_m,
    reverse_geocode,
)
from map_render import build_interactive_map_html, fetch_tile_bytes
from routing import RouteError, build_route
from storage import SQLiteStorage
from store import Event, Store
from webapp_auth import verify_map_token, verify_telegram_init_data

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("main")

_ORIG_EXTRACT = extract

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


def _format_age(ts: float, now: float) -> str:
    mins = max(0, int((now - ts) // 60))
    return f"{mins} мин назад" if mins < 60 else f"{mins // 60} ч {mins % 60} мин назад"


def _events_payload(store: Store | None, runtime_stats: dict | None = None) -> dict:
    now = time.time()
    items = store.active(now) if store is not None else []
    stats = runtime_stats or {}
    groups_count = (getattr(store, "groups_count", 0) if store is not None else 0) or len(config.GROUPS)
    last_msg_ts = stats.get("last_group_msg_ts") or (getattr(store, "last_message_ts", None) if store is not None else None)
    return {
        "updated_at": int(now),
        "radius_m": config.AVOID_RADIUS_M,
        "center": {"lat": config.CITY_LAT, "lon": config.CITY_LON},
        "groups_count": groups_count,
        "last_message_age": _format_age(last_msg_ts, now) if last_msg_ts is not None else "",
        "events": [
            {
                "lat": ev.lat,
                "lon": ev.lon,
                "place": ev.place,
                "kind": ev.kind,
                "confirmations": getattr(ev, "confirmations", 1),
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


def _authorize_web_request(request: web.Request) -> int:
    if not config.REQUIRE_WEBAPP_AUTH:
        return 0
    if not config.BOT_TOKEN:
        raise web.HTTPUnauthorized(text="Auth token not configured")
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    uid = verify_telegram_init_data(init_data, config.BOT_TOKEN)
    if uid is None:
        token = request.headers.get("X-Map-Token") or request.query.get("token", "")
        uid = verify_map_token(token, config.BOT_TOKEN)
    if uid is None:
        raise web.HTTPUnauthorized(text="Unauthorized")
    if config.RESTRICT_TO_ALLOWED_USER and config.ALLOWED_USER_ID and uid != config.ALLOWED_USER_ID:
        raise web.HTTPForbidden(text="Forbidden")
    return uid


async def _resolve_web_point(raw_point, http, cache, storage) -> tuple[float, float] | None:
    if isinstance(raw_point, dict):
        try:
            lat, lon = float(raw_point["lat"]), float(raw_point["lon"])
            return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None
        except (KeyError, TypeError, ValueError):
            return None
    if isinstance(raw_point, str) and raw_point.strip():
        text = raw_point.strip()
        pos, _ = await geocode_detailed(http, text, cache, storage=storage)
        if pos:
            return pos[0], pos[1]
        norm = await normalize_place(text, http=http, storage=storage)
        if norm and norm != text:
            pos, _ = await geocode_detailed(http, norm, cache, storage=storage)
            if pos:
                return pos[0], pos[1]
    return None


def _extract_user_from_init_data(init_data: str, uid: int) -> SimpleNamespace:
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    try:
        user_obj = json.loads(pairs.get("user") or "{}")
    except json.JSONDecodeError:
        user_obj = {}
    if not isinstance(user_obj, dict):
        user_obj = {}
    first_name = str(user_obj.get("first_name") or "")
    last_name = str(user_obj.get("last_name") or "")
    full_name = " ".join(p for p in (first_name, last_name) if p).strip() or "Пользователь"
    return SimpleNamespace(
        id=uid,
        username=user_obj.get("username") or "",
        first_name=first_name,
        last_name=last_name,
        full_name=full_name,
    )


def create_web_app(
    store: Store | None = None,
    http=None,
    cache=None,
    storage: SQLiteStorage | None = None,
    runtime_stats: dict | None = None,
    bot: Bot | None = None,
    user_origins: dict | None = None,
    known_users: set | None = None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    flush_pending=None,
) -> web.Application:
    app = web.Application()
    origins_ref = user_origins if user_origins is not None else {}
    known_ref = known_users if known_users is not None else set()

    async def ok(_request):
        if runtime_stats and runtime_stats.get("require_telethon") and not runtime_stats.get("telethon_connected"):
            return web.Response(status=503, text="telethon disconnected")
        if runtime_stats and runtime_stats.get("warmup_done") is False:
            return web.Response(status=503, text="warming up")
        return web.Response(text="ok")

    async def interactive_map(request: web.Request):
        uid = _authorize_request_or_401(request)
        payload = _events_payload(store, runtime_stats)
        if request.query.get("route") == "1" and last_route_requests is not None:
            route_view = (last_route_requests.get(uid) or {}).get("route_view")
            if route_view:
                payload["route"] = route_view
        html = build_interactive_map_html(payload)
        return web.Response(
            text=html,
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def api_events(request: web.Request):
        _authorize_request_or_401(request)
        return web.json_response(_events_payload(store, runtime_stats), headers={"Cache-Control": "no-store"})

    async def api_route(request: web.Request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Некорректный JSON"}, status=400)

        if not isinstance(body, dict):
            return web.json_response({"error": "Ожидается объект JSON"}, status=400)
        if "dest_lat" in body and "dest_lon" in body:
            if bot is None or store is None:
                return web.json_response({"ok": False, "error": "Сервис отправки в чат недоступен"}, status=503)
            init_data = str(body.get("init_data") or request.headers.get("X-Telegram-Init-Data") or "")
            uid = verify_telegram_init_data(init_data, config.BOT_TOKEN)
            if uid is None:
                token = request.headers.get("X-Map-Token") or request.query.get("token", "")
                uid = verify_map_token(token, config.BOT_TOKEN)
            if uid is None:
                return web.json_response({"ok": False, "error": "Требуется авторизация Telegram"}, status=403)
            if config.RESTRICT_TO_ALLOWED_USER and config.ALLOWED_USER_ID and uid != config.ALLOWED_USER_ID:
                return web.json_response({"ok": False, "error": "Доступ запрещён"}, status=403)

            user_ns = _extract_user_from_init_data(init_data, uid)
            await bot_module._ensure_user_registered(user_ns, bot, known_ref, storage=storage)

            try:
                dest_lat = float(body["dest_lat"])
                dest_lon = float(body["dest_lon"])
            except (KeyError, TypeError, ValueError):
                return web.json_response({"ok": False, "error": "Некорректные координаты назначения"}, status=400)

            if not (-90 <= dest_lat <= 90 and -180 <= dest_lon <= 180):
                return web.json_response({"ok": False, "error": "Координаты вне диапазона"}, status=400)

            origin_lat = body.get("origin_lat")
            origin_lon = body.get("origin_lon")
            if origin_lat is not None and origin_lon is not None:
                try:
                    o_lat, o_lon = float(origin_lat), float(origin_lon)
                except (TypeError, ValueError):
                    return web.json_response({"ok": False, "error": "Некорректная точка старта"}, status=400)
                if not (-90 <= o_lat <= 90 and -180 <= o_lon <= 180):
                    return web.json_response({"error": "Координаты вне диапазона"}, status=400)
                origin = (o_lat, o_lon)
                o_label = await reverse_geocode(http, o_lat, o_lon) if http is not None else ""
                origin_label = o_label or f"{o_lat:.4f}, {o_lon:.4f}"
                origins_ref[uid] = origin
                bot_module.USER_ORIGIN_META[uid] = {"label": origin_label, "ts": time.time()}
                if storage is not None:
                    await storage.set_user_origin(uid, o_lat, o_lon)
            else:
                saved = origins_ref.get(uid)
                if not saved:
                    return web.json_response({"ok": False, "need_origin": True}, status=200)
                origin = saved
                _, origin_full = bot_module._origin_display_label(origins_ref, uid)
                origin_label = origin_full or "Моя геопозиция"

            dest_rev = await reverse_geocode(http, dest_lat, dest_lon) if http is not None else ""
            dest_label = dest_rev or f"{dest_lat:.4f}, {dest_lon:.4f}"

            try:
                ok_sent, err_text = await bot_module.build_and_send_route_for_user(
                    bot,
                    user_ns,
                    origin,
                    (dest_lat, dest_lon),
                    origin_label,
                    dest_label,
                    store,
                    http,
                    origins_ref,
                    known_ref,
                    storage=storage,
                    user_radii=user_radii,
                    last_route_requests=last_route_requests,
                    active_route_watches=active_route_watches,
                    used_saved_origin=True,
                )
            except Exception as exc:
                await bot_module.report_user_error_to_admin(
                    bot,
                    user_ns,
                    "Маршрут с интерактивной карты",
                    f"{type(exc).__name__}: {exc}",
                    user_input=f"{dest_lat:.5f},{dest_lon:.5f}",
                )
                return web.json_response({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500)

            if not ok_sent:
                return web.json_response({"ok": False, "error": err_text or "Не удалось построить маршрут"}, status=422)
            return web.json_response({"ok": True})

        uid = _authorize_request_or_401(request)
        if store is None or http is None:
            return web.json_response({"error": "Сервис маршрутизации недоступен"}, status=503)

        origin = await _resolve_web_point(body.get("origin"), http, cache, storage)
        dest = await _resolve_web_point(body.get("destination"), http, cache, storage)
        if not origin or not dest:
            err_msg = "Не удалось распознать начальную или конечную точку"
            if bot is not None:
                user_ns = SimpleNamespace(id=uid, full_name=f"id: {uid}") if uid else None
                await bot_module.report_user_error_to_admin(
                    bot,
                    user_ns,
                    "Поиск адреса на интерактивной карте",
                    err_msg,
                    user_input=f"{body.get('origin')} -> {body.get('destination')}",
                )
            return web.json_response({"error": err_msg}, status=400)

        try:
            radius_m = max(100, min(int(body.get("radius_m") or config.AVOID_RADIUS_M), 1500))
        except (TypeError, ValueError):
            radius_m = config.AVOID_RADIUS_M

        # Пользователь явно строит маршрут — сначала доразбираем буфер
        # сообщений чата, чтобы маршрут учитывал самые свежие отметки.
        if flush_pending is not None:
            try:
                await flush_pending()
            except Exception:
                pass

        try:
            res = await build_route(http, origin, dest, store.active(), radius_m=radius_m)
        except RouteError as exc:
            if bot is not None:
                user_ns = SimpleNamespace(id=uid, full_name=f"id: {uid}") if uid else None
                await bot_module.report_user_error_to_admin(
                    bot,
                    user_ns,
                    "Построение маршрута на карте",
                    str(exc),
                    user_input=f"{body.get('origin')} -> {body.get('destination')}",
                )
            return web.json_response({"error": str(exc)}, status=502)

        return web.json_response(
            {
                "origin": {"lat": origin[0], "lon": origin[1]},
                "destination": {"lat": dest[0], "lon": dest[1]},
                "distance_m": res.route.distance_m,
                "duration_s": res.route.duration_s,
                "detoured": res.detoured,
                "hits_count": len(res.hits),
                "still_count": len(res.still),
                "route_coords": res.route.coords,
                "baseline_coords": res.baseline.coords,
                "google_url": bot_module.google_link(
                    origin,
                    dest,
                    res.route.coords,
                    with_waypoints=res.detoured,
                    baseline_coords=res.baseline.coords,
                ),
                "waze_url": bot_module.waze_link(dest),
            },
            headers={"Cache-Control": "no-store"},
        )

    def _authorize_request_or_401(request: web.Request) -> int:
        return _authorize_web_request(request)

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
    app.router.add_post("/api/route", api_route)
    app.router.add_get("/assets/{name}", asset_handler)
    app.router.add_get("/tiles/{z}/{x}/{y}.png", tile_handler)
    return app


async def start_health_server(
    store: Store | None = None,
    http=None,
    cache=None,
    storage: SQLiteStorage | None = None,
    runtime_stats: dict | None = None,
    bot: Bot | None = None,
    user_origins: dict | None = None,
    known_users: set | None = None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    flush_pending=None,
) -> web.AppRunner:
    app = create_web_app(
        store,
        http,
        cache=cache,
        storage=storage,
        runtime_stats=runtime_stats,
        bot=bot,
        user_origins=user_origins,
        known_users=known_users,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        flush_pending=flush_pending,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner


async def _call_extract(text: str, http):
    if extract is not _ORIG_EXTRACT:
        sig = inspect.signature(extract)
        if "http" in sig.parameters:
            return await extract(text, http=http)
        return await extract(text)
    return await extract(text, http=http)


async def _call_geocode(http, query: str, cache, storage):
    if geocode is not _ORIG_GEOCODE:
        sig = inspect.signature(geocode)
        if "storage" in sig.parameters:
            return await geocode(http, query, cache, storage=storage)
        return await geocode(http, query, cache)
    return await geocode(http, query, cache, storage=storage)


_ORIG_GEOCODE = geocode


def _remember_msg_events(
    msg_events: OrderedDict | None,
    chat_id: int | None,
    msg_id: int | None,
    points: list[tuple[float, float, str]],
):
    if msg_events is None or chat_id is None or msg_id is None or not points:
        return
    key = (chat_id, msg_id)
    msg_events[key] = points
    msg_events.move_to_end(key)
    while len(msg_events) > 2000:
        msg_events.popitem(last=False)


async def notify_route_watchers(
    bot: Bot | None,
    new_events: list[Event],
    active_route_watches: dict,
    user_alerts: dict,
):
    if bot is None or not new_events or not active_route_watches:
        return
    now = time.time()
    expired = [uid for uid, w in active_route_watches.items() if now - w.get("created_ts", 0) > 2700]
    for uid in expired:
        active_route_watches.pop(uid, None)

    for uid, watch in list(active_route_watches.items()):
        if not user_alerts.get(uid, True):
            continue
        coords = watch.get("coords") or []
        radius_m = watch.get("radius_m", config.AVOID_RADIUS_M)
        alerted = watch.setdefault("alerted", set())
        for ev in new_events:
            ev_key = (round(ev.lat, 4), round(ev.lon, 4), ev.kind)
            if ev_key in alerted:
                continue
            dist = min_dist_to_polyline_m(ev.lat, ev.lon, coords)
            if dist <= radius_m:
                kind_name = bot_module.KIND_RU.get(ev.kind, ev.kind)
                dest_label = watch.get("dest_label", "пункт назначения")
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🔄 Перестроить маршрут", callback_data="route:rebuild")]]
                )
                for attempt in range(2):
                    try:
                        await bot.send_message(
                            uid,
                            f"⚠️ <b>Новая отметка на вашем маршруте</b> ({html.escape(dest_label)}):\n"
                            f"• {html.escape(ev.place)} ({kind_name}, ~{round(dist)} м от пути)",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        alerted.add(ev_key)
                        break
                    except Exception as exc:
                        log.warning("route alert failed for %s: %s", uid, type(exc).__name__)
                        if not attempt:
                            await asyncio.sleep(0.5)


async def process_group_message(
    text: str,
    msg_ts: float,
    store: Store,
    http,
    cache,
    sem: asyncio.Semaphore,
    storage: SQLiteStorage | None = None,
    chat_id: int | None = None,
    msg_id: int | None = None,
    reply_to_msg_id: int | None = None,
    msg_events: OrderedDict | None = None,
    pre_extracted: list[dict] | None = None,
    is_edit: bool = False,
    persist: bool = True,
) -> list[Event]:
    clean_text = (text or "").strip()
    edited = False
    if is_edit and msg_events is not None:
        previous = msg_events.pop((chat_id, msg_id), [])
        for point in previous:
            if any(point in points for points in msg_events.values()):
                continue
            lat, lon, kind = point
            edited |= bool(store.remove_near(lat, lon, 1, cleared_ts=msg_ts, target_kinds={kind}))
    if len(clean_text) < 4 and reply_to_msg_id is None:
        if edited and storage is not None and persist:
            await storage.save_events(store.active())
        return []
    if hasattr(store, "record_group_message"):
        store.record_group_message(msg_ts)

    if reply_to_msg_id is not None and chat_id is not None and msg_events is not None:
        ref_points = msg_events.get((chat_id, reply_to_msg_id))
        if ref_points:
            action = classify_reply_action(clean_text)
            if action == "cleared":
                removed_total = 0
                for lat, lon, kind in ref_points:
                    kinds = {"checkpoint"} if kind == "checkpoint" else {"van", "patrol"}
                    removed_total += store.remove_near(lat, lon, 300, cleared_ts=msg_ts, target_kinds=kinds)
                if (removed_total or edited) and storage is not None and persist:
                    await storage.save_events(store.active())
                log.info("снято по реплаю: %d", removed_total)
                return []
            if action == "confirm":
                changed = False
                for lat, lon, kind in ref_points:
                    store.add(Event(msg_ts, lat, lon, "", kind))
                    changed = True
                if changed and storage is not None and persist:
                    await storage.save_events(store.active())
                log.info("подтверждено по реплаю")
                return []

    if pre_extracted is not None:
        items = pre_extracted
    else:
        if extract is _ORIG_EXTRACT and not should_analyze_message(clean_text):
            items = []
        else:
            async with sem:
                items = await _call_extract(clean_text, http)

    if not items:
        if edited and storage is not None and persist:
            await storage.save_events(store.active())
        return []

    stored_points: list[tuple[float, float, str]] = []
    added_events: list[Event] = []
    mutated = edited

    for it in items:
        pos = await _call_geocode(http, it["place_normalized"], cache, storage) or await _call_geocode(
            http, it["place"], cache, storage
        )
        if not pos:
            log.info("место не найдено")
            continue
        lat, lon, _ = pos
        event_ts = msg_ts - it["minutes_ago"] * 60
        if it["status"] == "cleared":
            target_kinds = {"checkpoint"} if it["kind"] == "checkpoint" else {"van", "patrol"}
            removed = store.remove_near(lat, lon, 300, cleared_ts=event_ts, target_kinds=target_kinds)
            if removed > 0:
                mutated = True
            log.info("снято отметок: %d", removed)
            continue

        ev = Event(event_ts, lat, lon, it["place_normalized"], it["kind"])
        added = store.add(ev)
        mutated = True
        stored_points.append((lat, lon, it["kind"]))
        if added:
            added_events.append(ev)
        log.info("отметка %s", "добавлена" if added else "обновлена/пропущена")

    _remember_msg_events(msg_events, chat_id, msg_id, stored_points)
    if mutated and storage is not None and persist:
        await storage.save_events(store.active())
    return added_events


class TelegramSnapshotStore:
    """Снепшот состояния (активные отметки + курсоры чатов) в «Избранном»
    того же Telegram-аккаунта. На бесплатном Render локальная БД умирает
    при деплое, а Telegram переживает всё: после рестарта восстанавливаем
    store из снепшота и не гоняем историю в Gemini заново."""

    MARKER = "TCKBOTSNAP"
    PREFIX = "TCKBOTSNAP:v1:"

    def __init__(self, tg, chunk_size: int = 3000, min_save_interval: float = 300.0, secret: str = ""):
        self.cipher = None
        if secret:
            digest = hashlib.sha256(("snapshot:" + secret).encode()).digest()
            self.cipher = Fernet(base64.urlsafe_b64encode(digest))
        self.tg = tg
        self.chunk_size = chunk_size
        self.min_save_interval = min_save_interval
        self._msg_ids: list[int] = []
        self._last_hash = ""
        self._last_save_ts = float("-inf")

    @classmethod
    def _make_parts(cls, payload_json: str, snap_id: int, chunk_size: int) -> list[str]:
        chunks = [payload_json[i : i + chunk_size] for i in range(0, len(payload_json), chunk_size)] or [""]
        total = len(chunks)
        return [f"{cls.PREFIX}{snap_id}:{i + 1}/{total}:{chunk}" for i, chunk in enumerate(chunks)]

    @classmethod
    def _parse_part(cls, text: str):
        if not text or not text.startswith(cls.PREFIX):
            return None
        try:
            body_snap, rest = text[len(cls.PREFIX) :].split(":", 1)
            idx_s, chunk = rest.split(":", 1)
            idx_part, total_part = idx_s.split("/", 1)
            return int(body_snap), int(idx_part), int(total_part), chunk
        except (ValueError, IndexError):
            return None

    async def _iter_own_parts(self) -> list[tuple[int, int, int, int, str]]:
        parts: list[tuple[int, int, int, int, str]] = []
        try:
            async for msg in self.tg.iter_messages("me", limit=500):
                text = getattr(msg, "raw_text", None) or getattr(msg, "text", None) or ""
                parsed = self._parse_part(text)
                if parsed is not None:
                    parts.append((getattr(msg, "id", 0),) + parsed)
        except Exception as exc:
            log.warning("snapshot iter failed: %s", type(exc).__name__)
            raise
        return parts

    async def load(self) -> dict | None:
        parts = await self._iter_own_parts()
        by_snap: dict[int, dict] = {}
        for msg_id, snap_id, idx, total, chunk in parts:
            entry = by_snap.setdefault(snap_id, {"total": total, "chunks": {}, "ids": {}})
            entry["chunks"][idx] = chunk
            entry["ids"][idx] = msg_id
        for snap_id in sorted(by_snap, reverse=True):
            entry = by_snap[snap_id]
            total = entry["total"]
            if len(entry["chunks"]) == total and all(i in entry["chunks"] for i in range(1, total + 1)):
                raw = "".join(entry["chunks"][i] for i in range(1, total + 1))
                encrypted = raw.startswith("enc.")
                if encrypted:
                    if not self.cipher:
                        raise InvalidToken
                    raw = self.cipher.decrypt(raw[4:].encode()).decode()
                try:
                    payload = json.loads(raw)
                    if not isinstance(payload, dict):
                        continue
                    if not encrypted and self.cipher:
                        payload.pop("users", None)
                except Exception:
                    continue
                self._msg_ids = [entry["ids"][i] for i in range(1, total + 1)]
                log.info("снапшот загружен из Telegram: snap_id=%s, частей=%d", snap_id, total)
                return payload
        return None

    async def save(self, payload: dict, force: bool = False) -> bool:
        core = {k: v for k, v in payload.items() if k != "saved_at"}
        core_hash = hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if core_hash == self._last_hash and not force:
            return False
        now_mono = time.monotonic()
        if not force and now_mono - self._last_save_ts < self.min_save_interval:
            return False
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if self.cipher:
            payload_json = "enc." + self.cipher.encrypt(payload_json.encode()).decode()
        elif payload.get("users"):
            raise ValueError("User snapshots require encryption")
        snap_id = time.time_ns() if self.cipher else int(payload.get("saved_at") or time.time())
        texts = self._make_parts(payload_json, snap_id, self.chunk_size)
        if len(texts) > 500:
            raise ValueError("Snapshot exceeds recovery window")
        new_ids: list[int] = []
        try:
            for text in texts:
                # Telethon markdown parsing can alter encrypted chunks containing underscores.
                options = {"parse_mode": None} if self.cipher else {}
                sent = await self.tg.send_message("me", text, **options)
                mid = getattr(sent, "id", None)
                if not mid:
                    raise ValueError("Missing message ID")
                new_ids.append(int(mid))
        except Exception as exc:
            log.warning("snapshot save failed: %s", type(exc).__name__)
            return False
        if self._msg_ids:
            try:
                await self.tg.delete_messages("me", self._msg_ids)
            except Exception as exc:
                log.warning("snapshot cleanup failed: %s", type(exc).__name__)
        self._msg_ids = new_ids
        self._last_hash = core_hash
        self._last_save_ts = now_mono
        log.info("снапшот сохранён в Telegram: частей=%d, отметок=%d", len(texts), len(core["events"]))
        return True


class PendingGroupMessages:
    """Буфер живых сообщений чата: раз в GROUP_FLUSH_SECONDS (или по
    достижении GROUP_FLUSH_BATCH_SIZE) отдаём их в Gemini одним батчем."""

    def __init__(self, max_wait_seconds: float = 120.0, batch_size: int = 15):
        self.max_wait_seconds = max_wait_seconds
        self.batch_size = batch_size
        self._items: list[dict] = []

    def __len__(self) -> int:
        return len(self._items)

    def enqueue(self, item: dict):
        self._items.append({**item, "_queued_at": time.monotonic()})

    def due(self, now_mono: float | None = None) -> bool:
        if not self._items:
            return False
        if len(self._items) >= self.batch_size:
            return True
        now_mono = time.monotonic() if now_mono is None else now_mono
        return now_mono - self._items[0]["_queued_at"] >= self.max_wait_seconds

    def retry(self, items):
        self._items[:0] = items

    def take(self) -> list[dict]:
        items, self._items = self._items, []
        return items


async def process_pending_batch(
    items: list[dict],
    store: Store,
    http,
    cache,
    sem: asyncio.Semaphore,
    storage: SQLiteStorage | None = None,
    msg_events: OrderedDict | None = None,
    use_batch: bool = True,
) -> list[Event]:
    """Разобрать накопленные лайв-сообщения одним батчем Gemini и применить
    строго в хронологическом порядке (реплеи — локально, как раньше)."""
    if not items:
        return []
    extracted_map: dict[int, list[dict]] = {}
    candidates = [
        (idx, it["text"])
        for idx, it in enumerate(items)
        if use_batch and it.get("reply_to_msg_id") is None and should_analyze_message(it["text"])
    ]
    batch_size = max(1, config.GROUP_FLUSH_BATCH_SIZE)
    for start in range(0, len(candidates), batch_size):
        chunk = candidates[start : start + batch_size]
        res_dict = await extract_batch(chunk, http=http)
        if res_dict:
            for idx_item, _ in chunk:
                if idx_item in res_dict:
                    extracted_map[idx_item] = res_dict[idx_item]

    async with store.write_lock:
        # Publish only after the entire batch and its cursors commit together.
        staged = copy.copy(store)
        staged.items = copy.deepcopy(store.items)
        refs = msg_events.copy() if msg_events is not None else OrderedDict()
        cursors = {}
        added = []
        for idx, it in enumerate(items):
            cid, mid = it.get("chat_id"), it.get("msg_id")
            added.extend(await process_group_message(
                it["text"], it["ts"], staged, http, cache, sem, storage=storage,
                chat_id=cid, msg_id=mid, reply_to_msg_id=it.get("reply_to_msg_id"),
                msg_events=refs, pre_extracted=extracted_map.get(idx),
                is_edit=bool(it.get("is_edit")), persist=False,
            ))
            if cid is not None and mid and not it.get("is_edit"):
                cursors[cid] = max(cursors.get(cid, 0), int(mid))
        active = staged.active()
        if storage is not None:
            await storage.checkpoint(active, cursors, serialize_refs(refs))
        store.items = staged.items
        store.last_event_ts = staged.last_event_ts
        store.last_message_ts = staged.last_message_ts
        if msg_events is not None:
            msg_events.clear()
            msg_events.update(refs)
        return [e for e in added if e in active]


def serialize_refs(refs):
    return [[cid, mid, points] for (cid, mid), points in refs.items()]


async def warmup_history(
    tg,
    groups: list[int],
    ttl_minutes: int,
    store: Store,
    http,
    cache,
    sem: asyncio.Semaphore,
    limit_per_group: int = 80,
    storage: SQLiteStorage | None = None,
    msg_events: OrderedDict | None = None,
    runtime_stats: dict | None = None,
):
    cutoff = time.time() - ttl_minutes * 60
    # Курсор последнего обработанного сообщения: уже виденные сообщения
    # повторно в Gemini не гоняем (актуально, когда БД пережила рестарт).
    known_cursors: dict[int, int] = {}
    if storage is not None:
        get_cursor = getattr(storage, "get_cursor", None)
        if get_cursor is not None:
            for chat_id in groups:
                try:
                    known_cursors[chat_id] = int(await get_cursor(chat_id))
                except Exception as exc:
                    log.warning("get_cursor failed for %s: %s", chat_id, type(exc).__name__)
                    if runtime_stats is not None:
                        raise
                    known_cursors[chat_id] = 0
    collected: list[tuple[float, int, int, int | None, str]] = []
    for chat_id in groups:
        try:
            async for msg in tg.iter_messages(chat_id, limit=limit_per_group):
                if not msg.date:
                    continue
                ts = msg.date.timestamp()
                if ts < cutoff:
                    break
                text = (getattr(msg, "raw_text", None) or getattr(msg, "text", None) or "").strip()
                if not text:
                    continue
                msg_id = getattr(msg, "id", None) or 0
                if msg_id and msg_id <= known_cursors.get(chat_id, 0):
                    continue
                reply_obj = getattr(msg, "reply_to", None)
                reply_to_id = getattr(reply_obj, "reply_to_msg_id", None) if reply_obj else getattr(msg, "reply_to_msg_id", None)
                collected.append((ts, chat_id, msg_id, reply_to_id, text))
        except Exception as exc:
            log.warning("warmup_history error for %s: %s", chat_id, type(exc).__name__)
            if runtime_stats is not None:
                raise

    collected.sort(key=lambda item: (item[0], item[2]))

    items = [dict(ts=ts, chat_id=cid, msg_id=mid, reply_to_msg_id=reply, text=text)
             for ts, cid, mid, reply, text in collected]
    size = max(1, config.GROUP_FLUSH_BATCH_SIZE)
    for start in range(0, len(items), size):
        await process_pending_batch(items[start:start+size], store, http, cache, sem,
                                    storage=storage, msg_events=msg_events,
                                    use_batch=extract is _ORIG_EXTRACT and bool(config.GEMINI_API_KEY))
        if config.GEMINI_API_KEY and start + size < len(items):
            await asyncio.sleep(2)

    if runtime_stats is not None:
        runtime_stats["warmup_done"] = True
    log.info("прогрев истории завершён: сообщений=%d, активных отметок=%d", len(collected), len(store.active()))


async def restore_snapshot(storage, snap):
    events = [Event(**entry) for entry in snap.get("events", [])]
    cursors = {int(cid): int(mid) for cid, mid in snap.get("cursors", {}).items()}
    return await storage.checkpoint(events, cursors, snap.get("refs", []), restore=snap)


async def main():
    if not config.GROUPS:
        raise SystemExit("В GROUPS нет ни одной группы. Запусти list_groups.py и впиши id.")

    http = httpx.AsyncClient(
        timeout=25.0,
        limits=httpx.Limits(max_connections=60, max_keepalive_connections=20),
    )
    storage = SQLiteStorage(config.DB_PATH)
    await storage.init()

    store = Store(config.TTL_MINUTES, checkpoint_ttl_minutes=config.CHECKPOINT_TTL_MINUTES, groups_count=len(config.GROUPS))
    ttl_horizon = max(config.TTL_MINUTES, config.CHECKPOINT_TTL_MINUTES) * 60
    cache = GeocodeMemoryCache(
        max_size=config.GEOCODE_CACHE_MAX_SIZE,
        ttl_seconds=config.GEOCODE_CACHE_TTL_HOURS * 3600,
    )
    sem = asyncio.Semaphore(3)
    user_origins: dict[int, tuple[float, float]] = {}
    known_users: set[int] = set()
    user_places: dict[int, dict[str, tuple[float, float, str]]] = {}
    user_radii: dict[int, int] = {}
    user_alerts: dict[int, bool] = {}
    last_route_requests: dict[int, dict] = {}
    active_route_watches: dict[int, dict] = {}
    msg_events: OrderedDict[tuple[int, int], list[tuple[float, float, str]]] = OrderedDict()
    runtime_stats: dict = {
        "telethon_connected": False,
        "require_telethon": True,
        "warmup_done": False,
        "last_group_msg_ts": None,
        "started_at": time.time(),
    }

    tg = TelegramClient(StringSession(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    bot = Bot(config.BOT_TOKEN)
    pending_messages = PendingGroupMessages(
        max_wait_seconds=config.GROUP_FLUSH_SECONDS,
        batch_size=config.GROUP_FLUSH_BATCH_SIZE,
    )
    _pending_flush_lock = asyncio.Lock()
    _last_force_flush_ts = [float("-inf")]

    async def flush_pending_now() -> list[Event]:
        async with _pending_flush_lock:
            if not runtime_stats["warmup_done"]:
                return []
            items = pending_messages.take()
            if not items:
                return []
            try:
                # History may include messages received while warming up.
                cursors = {cid: await storage.get_cursor(cid) for cid in {i["chat_id"] for i in items}}
                fresh = [i for i in items if i["is_edit"] or i["msg_id"] > cursors[i["chat_id"]]]
                fresh.sort(key=lambda i: (i.get("received_ts", i["ts"]), i["msg_id"]))
                added = await process_pending_batch(
                    fresh, store, http, cache, sem, storage=storage, msg_events=msg_events
                )
            except asyncio.CancelledError:
                pending_messages.retry(items)
                raise
            except Exception as exc:
                pending_messages.retry(items)
                runtime_stats["retry_at"] = time.monotonic() + 15
                log.warning("flush_pending error: %s", type(exc).__name__)
                await bot_module.report_user_error_to_admin(
                    bot,
                    None,
                    "Обработчик отложенных сообщений групп",
                    f"{type(exc).__name__}: {exc}",
                )
                return []
            if added:
                await notify_route_watchers(bot, added, active_route_watches, user_alerts)
            return added

    async def flush_pending_on_demand() -> list[Event]:
        # Явный запрос пользователя (/events, маршрут): доразбираем буфер
        # сейчас, но не чаще раза в 20 секунд, чтобы ожидание маршрута не
        # превращалось в лавину батчей при частых запросах.
        if not pending_messages and not _pending_flush_lock.locked():
            return []
        if _pending_flush_lock.locked():
            async with _pending_flush_lock:
                return []
        now_mono = time.monotonic()
        if now_mono - _last_force_flush_ts[0] < 20.0:
            return []
        _last_force_flush_ts[0] = now_mono
        return await flush_pending_now()

    # bot.py дёргает этот хук перед чтением активных отметок (/events,
    # построение маршрута, /status), чтобы показывать свежие данные.
    store.flush_pending = flush_pending_on_demand

    snapshot_store = TelegramSnapshotStore(tg, secret=os.getenv("SNAPSHOT_SECRET") or config.BOT_TOKEN)
    snapshot_lock = asyncio.Lock()

    async def collect_snapshot_payload() -> dict:
        cursors = {gid: await storage.get_cursor(gid) for gid in config.GROUPS}
        notified_ids = bot_module._NOTIFIED_NEW_USERS.union(await storage.load_notified_users())
        return {
            "v": 2,
            "saved_at": int(time.time()),
            "users": await storage.load_users(),
            "refs": serialize_refs(msg_events),
            "events": [
                {
                    "ts": e.ts,
                    "lat": e.lat,
                    "lon": e.lon,
                    "place": e.place,
                    "kind": e.kind,
                    "confirmations": e.confirmations,
                }
                for e in store.active()
            ],
            "cursors": cursors,
            "notified_user_ids": sorted(int(uid) for uid in notified_ids),
        }

    async def maybe_save_snapshot(force: bool = False) -> bool:
        try:
            async with snapshot_lock:
                async with store.write_lock:
                    payload = await collect_snapshot_payload()
                return await snapshot_store.save(payload, force=force)
        except Exception as exc:
            log.warning("snapshot collect/save failed: %s", type(exc).__name__)
            return False

    async def pending_flush_loop():
        while True:
            await asyncio.sleep(1.0)
            if not runtime_stats["warmup_done"]:
                continue
            if pending_messages.due() and time.monotonic() >= runtime_stats.get("retry_at", 0):
                await flush_pending_now()
            if time.monotonic() >= runtime_stats.get("next_snapshot", 0):
                runtime_stats["next_snapshot"] = time.monotonic() + 30
                await maybe_save_snapshot()

    runner = None
    warmup_task = None
    pending_flush_task = None
    telethon_watchdog_task = None
    services = []

    try:
        await tg.connect()
        if not await tg.is_user_authorized():
            raise SystemExit("Сессия Telegram недействительна. Создай новую: python make_session.py")
        runtime_stats["telethon_connected"] = True
        await tg.get_dialogs()

        snap = await snapshot_store.load()
        if snap is not None:
            await restore_snapshot(storage, snap)
        for cid, mid, points in await storage.load_refs():
            msg_events[cid, mid] = [tuple(point) for point in points]
        persisted_events = await storage.load_events(time.time() - ttl_horizon)
        if persisted_events:
            loaded_count = store.load_events(persisted_events)
            log.info("восстановлено отметок из БД: %d", loaded_count)

        for row in await storage.load_users():
            uid = int(row["user_id"])
            known_users.add(uid)
            # Уже существующие юзеры админу не «новы»: помечаем уведомлёнными
            # (в памяти и в реестре), чтобы после purge они не пришли снова.
            bot_module._NOTIFIED_NEW_USERS.add(uid)
            await storage.mark_user_notified(uid)
            bot_module.USER_LABELS[uid] = str(row["label"])
            if row["origin_lat"] is not None and row["origin_lon"] is not None:
                user_origins[uid] = (float(row["origin_lat"]), float(row["origin_lon"]))
            if row["home_lat"] is not None and row["home_lon"] is not None:
                user_places.setdefault(uid, {})["home"] = (
                    float(row["home_lat"]),
                    float(row["home_lon"]),
                    str(row["home_label"] or "Дом"),
                )
            if row["work_lat"] is not None and row["work_lon"] is not None:
                user_places.setdefault(uid, {})["work"] = (
                    float(row["work_lat"]),
                    float(row["work_lon"]),
                    str(row["work_label"] or "Работа"),
                )
            if row["radius_m"] is not None:
                user_radii[uid] = int(row["radius_m"])
            user_alerts[uid] = bool(row["alerts_enabled"])

        for _notified_uid in await storage.load_notified_users():
            bot_module._NOTIFIED_NEW_USERS.add(int(_notified_uid))

        async def on_new_message(ev):
            runtime_stats["last_group_msg_ts"] = time.time()
            runtime_stats["telethon_connected"] = tg.is_connected()
            try:
                reply_obj = getattr(ev.message, "reply_to", None)
                reply_to_id = getattr(reply_obj, "reply_to_msg_id", None) if reply_obj else getattr(ev.message, "reply_to_msg_id", None)
                # Не разбираем по одному: копим в буфер, флаш — батчем раз в
                # GROUP_FLUSH_SECONDS или по 15 сообщений (см. pending_flush_loop).
                pending_messages.enqueue(
                    {
                        "text": ev.raw_text or "",
                        "ts": ev.message.date.timestamp(),
                        "chat_id": ev.chat_id,
                        "msg_id": ev.message.id,
                        "reply_to_msg_id": reply_to_id,
                        "is_edit": False,
                    }
                )
            except Exception as exc:
                log.warning("on_new_message error: %s", type(exc).__name__)

        async def on_edited_message(ev):
            runtime_stats["last_group_msg_ts"] = time.time()
            try:
                pending_messages.enqueue(
                    {
                        "text": ev.raw_text or "",
                        "ts": ev.message.date.timestamp(),
                        "chat_id": ev.chat_id,
                        "msg_id": ev.message.id,
                        "reply_to_msg_id": getattr(ev.message, "reply_to_msg_id", None),
                        "received_ts": time.time(),
                        "is_edit": True,
                    }
                )
            except Exception as exc:
                log.warning("on_edited_message error: %s", type(exc).__name__)

        tg.add_event_handler(on_new_message, events.NewMessage(chats=config.GROUPS, incoming=True))
        tg.add_event_handler(on_edited_message, events.MessageEdited(chats=config.GROUPS, incoming=True))

        await bot_module.setup_bot_ui(bot)
        dp = Dispatcher(
            storage=MemoryStorage(),
            store=store,
            http=http,
            cache=cache,
            user_origins=user_origins,
            known_users=known_users,
            user_places=user_places,
            user_radii=user_radii,
            user_alerts=user_alerts,
            last_route_requests=last_route_requests,
            active_route_watches=active_route_watches,
            runtime_stats=runtime_stats,
        )
        dp["storage"] = storage
        dp.include_router(bot_module.router)

        runner = await start_health_server(
            store,
            http,
            cache=cache,
            storage=storage,
            runtime_stats=runtime_stats,
            bot=bot,
            user_origins=user_origins,
            known_users=known_users,
            user_radii=user_radii,
            last_route_requests=last_route_requests,
            active_route_watches=active_route_watches,
            flush_pending=flush_pending_on_demand,
        )
        pending_flush_task = asyncio.create_task(pending_flush_loop())

        async def warmup_then_snapshot():
            await warmup_history(
                tg,
                config.GROUPS,
                max(config.TTL_MINUTES, config.CHECKPOINT_TTL_MINUTES),
                store,
                http,
                cache,
                sem,
                storage=storage,
                msg_events=msg_events,
                runtime_stats=runtime_stats,
                limit_per_group=config.WARMUP_LIMIT_PER_GROUP,
            )
            await maybe_save_snapshot(force=True)

        warmup_task = asyncio.create_task(warmup_then_snapshot())

        async def watch_telethon_status():
            while True:
                await asyncio.sleep(15)
                runtime_stats["telethon_connected"] = tg.is_connected()

        telethon_watchdog_task = asyncio.create_task(watch_telethon_status())
        log.info("запущено: слежу за %d групп(ами)", len(config.GROUPS))
        services = [asyncio.ensure_future(tg.run_until_disconnected()),
                    asyncio.create_task(dp.start_polling(bot, close_bot_session=False)),
                    pending_flush_task, telethon_watchdog_task]
        # An exited poller or failed worker must not leave a healthy-looking process.
        watched = set(services + [warmup_task])
        while watched:
            done, watched = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if done != {warmup_task}:
                break
    finally:
        tasks = {t for t in [*services, warmup_task, pending_flush_task, telethon_watchdog_task] if t}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if runtime_stats["warmup_done"]:
            try:
                await asyncio.wait_for(flush_pending_now(), timeout=5)
            except asyncio.TimeoutError:
                log.warning("shutdown flush timed out")
            try:
                await asyncio.wait_for(maybe_save_snapshot(force=True), timeout=10)
            except asyncio.TimeoutError:
                log.warning("shutdown snapshot timed out")
        if runner is not None:
            await runner.cleanup()
        if tg.is_connected():
            await tg.disconnect()
        await bot.session.close()
        await http.aclose()
        await extract_module.close_client()
        await storage.close()


if __name__ == "__main__":
    asyncio.run(main())
