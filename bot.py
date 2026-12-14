import logging
import re
import time
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonCommands,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

import config
from extract import extract_route_points, normalize_place
from geo import geocode_detailed, min_dist_to_polyline_m, sample_points
from map_render import render_events_map, render_route_map
from routing import RouteError, build_route

log = logging.getLogger("bot")

router = Router()

BOT_DESCRIPTION = (
    "🛡 Навигатор безопасных маршрутов\n\n"
    "Строю маршруты по городу в объезд свежих отметок ТЦК, патрулей и блокпостов из локальных чатов.\n\n"
    "• 🗺 Карта объезда с нанесёнными отметками\n"
    "• 📍 Построение пути от вашей геопозиции или между любыми адресами\n"
    "• 🔗 Готовая ссылка для Google Maps\n"
    "• 📡 Список активных отметок в реальном времени\n\n"
    "Нажмите «Старт», чтобы начать."
)

BOT_SHORT_DESCRIPTION = (
    "🛡 Маршруты в объезд свежих отметок из городских чатов: карта, список отметок и ссылка в Google Maps."
)

BOT_COMMANDS = [
    BotCommand(command="start", description="Главное меню и инструкция"),
    BotCommand(command="events", description="Активные отметки на карте"),
    BotCommand(command="help", description="Написать разработчику"),
]

BTN_EVENTS = "📡 Активные отметки"
BTN_HELP = "ℹ️ Помощь"
BTN_ACTIVE_USERS = "👥 Активные юзеры"

BASE_KEYBOARD_ROWS = [
    [KeyboardButton(text=BTN_EVENTS), KeyboardButton(text=BTN_HELP)],
]


def _build_keyboard(extra_rows=()) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[*BASE_KEYBOARD_ROWS, *extra_rows],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Куда едем? Или: Откуда -> Куда",
    )


MAIN_KEYBOARD = _build_keyboard()
ADMIN_KEYBOARD = _build_keyboard([[KeyboardButton(text=BTN_ACTIVE_USERS)]])

USER_LABELS: dict[int, str] = {}
WAITING_SUPPORT_USERS: set[int] = set()
SUPPORT_REPLY_TARGETS: dict[int, int] = {}

HELP = (
    "🛡 <b>Навигатор объезда</b>\n"
    "Строю маршруты в обход свежих отметок ТЦК, патрулей и блокпостов из городских чатов.\n\n"
    "<b>Как построить маршрут</b>\n"
    "1️⃣ <b>Одной строкой</b> — напишите откуда и куда простыми словами:\n"
    "• <code>Преображенская 24 -&gt; Аркадия</code>\n"
    "• <code>Преображенская 24 на Аркадию</code>\n"
    "• <code>от Привоза до парка Шевченко</code>\n\n"
    "2️⃣ <b>От вашей геопозиции</b>\n"
    "Пришлите геопозицию через скрепку (📎 → Геопозиция) и затем отправьте точку назначения.\n\n"
    "<b>Что вы получите</b>\n"
    "🗺 Карту со схемой объезда и отметками\n"
    "🔗 Готовую ссылку для Google Maps\n"
    "📡 <code>/events</code> — карта и список активных отметок\n\n"
    "⚠️ <i>Отметки берутся только из сообщений в чатах: бот не видит самых свежих событий и не отличает ложные.</i>"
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


def _format_user(user) -> str:
    if user is None:
        return "неизвестный пользователь"
    full_name = getattr(user, "full_name", None) or " ".join(
        part for part in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if part
    ) or "Без имени"
    username = getattr(user, "username", None)
    handle = f"@{username}, " if username else ""
    return f"{full_name} ({handle}id: {user.id})"


def _keyboard_for_user(user_id: int | None) -> ReplyKeyboardMarkup:
    if config.ALLOWED_USER_ID and user_id == config.ALLOWED_USER_ID:
        return ADMIN_KEYBOARD
    return MAIN_KEYBOARD


def _interactive_map_markup() -> InlineKeyboardMarkup | None:
    if not config.WEBAPP_URL.startswith("https://"):
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🗺 Открыть интерактивную карту", web_app=WebAppInfo(url=f"{config.WEBAPP_URL}/map"))]]
    )


def _format_events_list(items: list) -> str:
    checkpoints = [e for e in items if e.kind == "checkpoint"]
    others = [e for e in items if e.kind != "checkpoint"]
    sections = []
    if checkpoints:
        sections.append("🧱 Блокпосты (за 1.5 ч):\n" + "\n".join(_line(e) for e in checkpoints))
    if others:
        sections.append("🚐 ТЦК и патрули (за 1 ч):\n" + "\n".join(_line(e) for e in others))
    full_text = "\n\n".join(sections)
    if len(full_text) <= 4000:
        return full_text
    return full_text[:3980].rsplit("\n", 1)[0] + "\n…"


def _purge_user_data(user_id: int | None, user_origins: dict, known_users: set):
    if user_id is None:
        return
    user_origins.pop(user_id, None)
    known_users.discard(user_id)
    USER_LABELS.pop(user_id, None)
    WAITING_SUPPORT_USERS.discard(user_id)


async def _notify_admin(bot, text: str):
    if not config.ALLOWED_USER_ID or bot is None:
        return
    try:
        await bot.send_message(config.ALLOWED_USER_ID, text)
    except Exception as exc:
        log.warning("admin notify failed: %s", type(exc).__name__)


async def _ensure_user_registered(user, bot, known_users: set):
    if user is None:
        return
    USER_LABELS[user.id] = _format_user(user)
    if user.id in known_users:
        return
    known_users.add(user.id)
    if user.id != config.ALLOWED_USER_ID:
        await _notify_admin(bot, f"🟢 Пользователь начал пользоваться ботом:\n{_format_user(user)}")


async def _handle_forbidden(user, bot, user_origins: dict, known_users: set):
    if user is None:
        return
    _purge_user_data(user.id, user_origins, known_users)
    if user.id != config.ALLOWED_USER_ID:
        await _notify_admin(
            bot,
            f"🔴 Пользователь заблокировал бота:\n{_format_user(user)}\nВсе данные пользователя удалены.",
        )


async def _safe_chat_action(message: Message, action: str, user_origins: dict, known_users: set) -> bool:
    try:
        await message.bot.send_chat_action(message.chat.id, action)
        return True
    except TelegramForbiddenError:
        await _handle_forbidden(message.from_user, message.bot, user_origins, known_users)
        return False
    except TelegramAPIError as exc:
        log.warning("send_chat_action failed: %s", type(exc).__name__)
        return True


async def _safe_answer(message: Message, text: str, user_origins: dict, known_users: set, **kwargs):
    try:
        return await message.answer(text, **kwargs)
    except TelegramForbiddenError:
        await _handle_forbidden(message.from_user, message.bot, user_origins, known_users)
        return None
    except TelegramAPIError as exc:
        log.warning("answer failed: %s", type(exc).__name__)
        return None


async def _safe_edit_status(status_msg, text: str):
    if status_msg is None:
        return
    try:
        await status_msg.edit_text(text)
    except TelegramAPIError:
        pass


async def _safe_delete_status(status_msg):
    if status_msg is None:
        return
    try:
        await status_msg.delete()
    except TelegramAPIError:
        pass


async def _safe_answer_photo(
    message: Message,
    photo: BufferedInputFile,
    caption: str,
    user_origins: dict,
    known_users: set,
    **kwargs,
) -> bool:
    try:
        await message.answer_photo(photo=photo, caption=caption, **kwargs)
        return True
    except TelegramForbiddenError:
        await _handle_forbidden(message.from_user, message.bot, user_origins, known_users)
        return False
    except TelegramAPIError as exc:
        log.warning("answer_photo failed: %s", type(exc).__name__)
        return False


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


@router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, user_origins: dict, known_users: set):
    chat_type = getattr(event.chat, "type", "private")
    if chat_type != "private":
        return
    user = event.from_user
    if user is None:
        return
    old_status = getattr(event.old_chat_member, "status", None)
    new_status = getattr(event.new_chat_member, "status", None)

    if new_status in {"kicked", "left"}:
        _purge_user_data(user.id, user_origins, known_users)
        if user.id != config.ALLOWED_USER_ID:
            verb = "заблокировал бота" if new_status == "kicked" else "остановил бота"
            await _notify_admin(
                event.bot,
                f"🔴 Пользователь {verb}:\n{_format_user(user)}\nВсе данные пользователя удалены.",
            )
    elif new_status == "member" and old_status in {"kicked", "left", None}:
        USER_LABELS[user.id] = _format_user(user)
        if user.id not in known_users:
            known_users.add(user.id)
            if user.id != config.ALLOWED_USER_ID:
                await _notify_admin(
                    event.bot,
                    f"🟢 Пользователь начал/возобновил работу с ботом:\n{_format_user(user)}",
                )


async def setup_bot_ui(bot: Bot):
    steps = (
        ("set_my_commands", bot.set_my_commands(BOT_COMMANDS)),
        ("set_chat_menu_button", bot.set_chat_menu_button(menu_button=MenuButtonCommands())),
        ("set_my_description", bot.set_my_description(description=BOT_DESCRIPTION)),
        ("set_my_short_description", bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION)),
    )
    for name, coro in steps:
        try:
            await coro
        except TelegramAPIError as exc:
            log.warning("%s failed: %s", name, type(exc).__name__)


def _remember_support_reply_target(admin_msg_id: int | None, user_id: int | None):
    if admin_msg_id is None or user_id is None:
        return
    SUPPORT_REPLY_TARGETS[admin_msg_id] = user_id
    while len(SUPPORT_REPLY_TARGETS) > 500:
        oldest_key = next(iter(SUPPORT_REPLY_TARGETS))
        SUPPORT_REPLY_TARGETS.pop(oldest_key, None)


def _extract_support_target(reply_msg) -> int | None:
    if reply_msg is None:
        return None
    reply_id = getattr(reply_msg, "message_id", None)
    if reply_id in SUPPORT_REPLY_TARGETS:
        return SUPPORT_REPLY_TARGETS[reply_id]
    reply_text = getattr(reply_msg, "text", None) or ""
    if "📩 Сообщение в поддержку от пользователя:" in reply_text:
        match = re.search(r"\bid:\s*(\d+)\)", reply_text)
        if match:
            return int(match.group(1))
    return None


async def _try_handle_admin_reply(message: Message, user_origins: dict, known_users: set) -> bool:
    user_id = message.from_user.id if message.from_user else None
    if not config.ALLOWED_USER_ID or user_id != config.ALLOWED_USER_ID:
        return False
    target_user_id = _extract_support_target(getattr(message, "reply_to_message", None))
    if target_user_id is None:
        return False
    reply_text = (message.text or "").strip()
    if not reply_text:
        return True
    try:
        await message.bot.send_message(target_user_id, f"💬 Ответ разработчика:\n\n{reply_text}")
    except TelegramForbiddenError:
        _purge_user_data(target_user_id, user_origins, known_users)
        await _safe_answer(
            message,
            "🔴 Не удалось отправить: пользователь заблокировал бота.",
            user_origins,
            known_users,
            reply_markup=ADMIN_KEYBOARD,
        )
        return True
    except TelegramAPIError as exc:
        log.warning("support reply failed: %s", type(exc).__name__)
        await _safe_answer(
            message,
            "Не удалось отправить ответ пользователю.",
            user_origins,
            known_users,
            reply_markup=ADMIN_KEYBOARD,
        )
        return True
    await _safe_answer(
        message,
        "✅ Ответ отправлен пользователю.",
        user_origins,
        known_users,
        reply_markup=ADMIN_KEYBOARD,
    )
    return True


@router.message(Command("start"))
async def on_help(message: Message, user_origins: dict, known_users: set):
    await _ensure_user_registered(message.from_user, message.bot, known_users)
    user_id = message.from_user.id if message.from_user else None
    if user_id is not None:
        WAITING_SUPPORT_USERS.discard(user_id)
    await _safe_answer(
        message,
        HELP,
        user_origins,
        known_users,
        parse_mode="HTML",
        reply_markup=_keyboard_for_user(user_id),
    )


@router.message(Command("help"))
@router.message(F.text == BTN_HELP)
async def on_support(message: Message, user_origins: dict, known_users: set):
    await _ensure_user_registered(message.from_user, message.bot, known_users)
    user_id = message.from_user.id if message.from_user else None
    if user_id is not None:
        WAITING_SUPPORT_USERS.add(user_id)
    await _safe_answer(
        message,
        "Введите сообщение, оно отправится разработчику, и он вам ответит.",
        user_origins,
        known_users,
        reply_markup=_keyboard_for_user(user_id),
    )


@router.message(Command("events"))
@router.message(F.text == BTN_EVENTS)
async def on_events(message: Message, store, user_origins: dict, known_users: set, http=None):
    await _ensure_user_registered(message.from_user, message.bot, known_users)
    user_id = message.from_user.id if message.from_user else None
    if user_id is not None:
        WAITING_SUPPORT_USERS.discard(user_id)
    kb = _keyboard_for_user(user_id)
    items = store.active_overview() if hasattr(store, "active_overview") else store.active()
    if not items:
        await _safe_answer(message, "Активных отметок нет.", user_origins, known_users, reply_markup=kb)
        return
    await _safe_answer(
        message,
        _format_events_list(items),
        user_origins,
        known_users,
        reply_markup=kb,
    )
    if http is not None:
        await _safe_chat_action(message, "upload_photo", user_origins, known_users)
        map_jpg = await render_events_map(
            http,
            items,
            config.AVOID_RADIUS_M,
            city_center=(config.CITY_LAT, config.CITY_LON),
        )
        if map_jpg:
            photo = BufferedInputFile(map_jpg, filename="events.jpg")
            await _safe_answer_photo(
                message,
                photo,
                "🗺 Карта активных отметок (ТЦК и патрули за 1 ч, блокпосты за 1.5 ч)",
                user_origins,
                known_users,
                reply_markup=_interactive_map_markup(),
            )


@router.message(F.text == BTN_ACTIVE_USERS)
async def on_active_users(message: Message, user_origins: dict, known_users: set):
    user_id = message.from_user.id if message.from_user else None
    if user_id is not None:
        WAITING_SUPPORT_USERS.discard(user_id)
    if not config.ALLOWED_USER_ID or user_id != config.ALLOWED_USER_ID:
        await _safe_answer(
            message,
            "Эта кнопка доступна только администратору.",
            user_origins,
            known_users,
            reply_markup=_keyboard_for_user(user_id),
        )
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users)
    other_ids = sorted(uid for uid in known_users if uid != config.ALLOWED_USER_ID)
    if not other_ids:
        await _safe_answer(
            message,
            "Активных пользователей пока нет.",
            user_origins,
            known_users,
            reply_markup=ADMIN_KEYBOARD,
        )
        return
    lines = []
    for uid in other_ids:
        label = USER_LABELS.get(uid, f"id: {uid}")
        origin_mark = " 📍" if uid in user_origins else ""
        lines.append(f"• {label}{origin_mark}")
    text = f"👥 Активные пользователи ({len(other_ids)}):\n" + "\n".join(lines)
    await _safe_answer(
        message,
        text[:4000],
        user_origins,
        known_users,
        reply_markup=ADMIN_KEYBOARD,
    )


@router.message(F.location)
async def on_location(message: Message, user_origins: dict, known_users: set):
    await _ensure_user_registered(message.from_user, message.bot, known_users)
    user_id = message.from_user.id if message.from_user else None
    if user_id is not None:
        WAITING_SUPPORT_USERS.discard(user_id)
        user_origins[user_id] = (message.location.latitude, message.location.longitude)
    await _safe_answer(
        message,
        "Точку «откуда» запомнил. Теперь напиши, куда едешь.",
        user_origins,
        known_users,
        reply_markup=_keyboard_for_user(user_id),
    )


async def _resolve(http, place: str, cache: dict) -> tuple[tuple | None, str]:
    pos, err1 = await geocode_detailed(http, place, cache)
    if pos:
        return pos, place
    normalized = await normalize_place(place)
    if normalized and normalized != place:
        pos, err2 = await geocode_detailed(http, normalized, cache)
        if pos:
            return pos, f"{place} -> {normalized}"
        return None, f"{place} -> {normalized} ({err2})"
    return None, f"{place} ({err1}; Gemini: '{normalized or 'пусто'}')"


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, store, http, cache, user_origins: dict, known_users: set):
    await _ensure_user_registered(message.from_user, message.bot, known_users)
    user_id = message.from_user.id if message.from_user else None
    if await _try_handle_admin_reply(message, user_origins, known_users):
        return
    if user_id is not None and user_id in WAITING_SUPPORT_USERS:
        WAITING_SUPPORT_USERS.discard(user_id)
        support_text = (message.text or "").strip()
        if config.ALLOWED_USER_ID and message.bot is not None:
            try:
                sent_msg = await message.bot.send_message(
                    config.ALLOWED_USER_ID,
                    f"📩 Сообщение в поддержку от пользователя:\n{_format_user(message.from_user)}\n\n{support_text}",
                )
                _remember_support_reply_target(getattr(sent_msg, "message_id", None), user_id)
            except Exception as exc:
                log.warning("support forward failed: %s", type(exc).__name__)
        await _safe_answer(
            message,
            "✅ Сообщение отправлено разработчику. Ожидайте ответ.",
            user_origins,
            known_users,
            reply_markup=_keyboard_for_user(user_id),
        )
        return
    saved_origin = user_origins.get(user_id) if user_id is not None else None

    if not await _safe_chat_action(message, "typing", user_origins, known_users):
        return
    status_msg = await _safe_answer(message, "⏳ Ищу адреса и строю маршрут...", user_origins, known_users)
    if status_msg is None and user_id not in known_users:
        return

    text = message.text.strip()
    parsed = parse_route_parts(text)
    if parsed is None and not saved_origin:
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
            await _safe_delete_status(status_msg)
            await _safe_answer(message, "Не нашёл:\n• " + "\n• ".join(missing), user_origins, known_users)
            return
        origin, dest = (o[0], o[1]), (d[0], d[1])
    else:
        if not saved_origin:
            await _safe_delete_status(status_msg)
            await _safe_answer(
                message,
                "Сначала пришли геопозицию или напиши «откуда -> куда» (или «откуда на куда»).",
                user_origins,
                known_users,
            )
            return
        d, d_info = await _resolve(http, text, cache)
        if not d:
            await _safe_delete_status(status_msg)
            await _safe_answer(message, f"Не нашёл: {d_info}", user_origins, known_users)
            return
        origin, dest = saved_origin, (d[0], d[1])

    await _safe_edit_status(status_msg, "⏳ Подбираю безопасный объезд и рисую карту...")
    if not await _safe_chat_action(message, "typing", user_origins, known_users):
        await _safe_delete_status(status_msg)
        return
    active_events = store.active()

    try:
        res = await build_route(http, origin, dest, active_events)
    except RouteError as exc:
        await _safe_delete_status(status_msg)
        await _safe_answer(message, str(exc), user_origins, known_users)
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
    map_img = await render_route_map(http, origin, dest, res, active_events, config.AVOID_RADIUS_M)

    if map_img:
        await _safe_edit_status(status_msg, "📤 Отправляю карту...")
        if not await _safe_chat_action(message, "upload_photo", user_origins, known_users):
            await _safe_delete_status(status_msg)
            return
        photo = BufferedInputFile(map_img, filename="route.jpg")
        if len(body) <= 1024:
            await _safe_answer_photo(message, photo, body, user_origins, known_users)
        else:
            short_caption = head[:1000] + ("..." if len(head) > 1000 else "")
            if await _safe_answer_photo(message, photo, short_caption, user_origins, known_users):
                await _safe_answer(message, body, user_origins, known_users, disable_web_page_preview=True)
        await _safe_delete_status(status_msg)
    else:
        await _safe_answer(message, body, user_origins, known_users, disable_web_page_preview=True)
        await _safe_delete_status(status_msg)
