import html
import logging
import re
import time
import traceback
from types import SimpleNamespace
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonCommands,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

import config
from extract import GEMINI_STATS, extract_route_points, gemini_text_cache_sizes, normalize_place
from geo import (
    CACHE_STATS,
    PROVIDER_STATS,
    geocode_detailed,
    min_dist_to_polyline_m,
    reverse_geocode,
    select_detour_waypoints,
    short_place_label,
)
from map_render import prepare_overview_events, render_events_map, render_route_map
from routing import RouteError, build_route
from store import Event
from webapp_auth import append_map_token

log = logging.getLogger("bot")

router = Router()


class SupportState(StatesGroup):
    waiting_message = State()


class OriginTextState(StatesGroup):
    # Юзер нажал «📍 Моя геопозиция» (или бот сам попросил точку
    # «откуда»): следующий одиночный адрес текстом — это адрес
    # отправления, его запоминаем как saved origin и спрашиваем «куда».
    waiting_address = State()


BOT_DESCRIPTION = (
    "🛡 Навигатор безопасных маршрутов\n\n"
    "Строю маршруты по городу в объезд свежих отметок ТЦК, патрулей ТЦК и блокпостов из локальных чатов.\n\n"
    "• 🗺 Карта объезда с нанесёнными отметками\n"
    "• 📍 Построение пути от вашей геопозиции (включая Live Location) или между любыми адресами\n"
    "• 🔗 Ссылки для Google Maps, Waze и Apple Maps\n"
    "• 📡 Интерактивная карта и оповещения по маршруту\n\n"
    "Нажмите «Старт», чтобы начать."
)

BOT_SHORT_DESCRIPTION = (
    "🛡 Маршруты в объезд свежих отметок из городских чатов: карта, оповещения и ссылки в навигаторы."
)

BOT_COMMANDS = [
    BotCommand(command="start", description="Главное меню и инструкция"),
    BotCommand(command="events", description="Активные отметки на карте"),
    BotCommand(command="map", description="Интерактивная карта отметок"),
    BotCommand(command="help", description="Справка по использованию"),
    BotCommand(command="support", description="Написать разработчику"),
    BotCommand(command="home", description="Задать или поехать домой"),
    BotCommand(command="work", description="Задать или поехать на работу"),
    BotCommand(command="alerts", description="Оповещения по маршруту (вкл/выкл)"),
    BotCommand(command="cancel", description="Отменить текущее действие"),
]

BTN_LOCATION = "📍 Моя геопозиция"
BTN_EVENTS = "📡 Активные отметки"
BTN_MAP = "🗺 Карта"
BTN_REPEAT = "🔄 Повторить"
BTN_HELP = "❓ Помощь"
# Редкие «Инструкция»/«Поддержка» объединены в одну кнопку «Помощь»:
# она показывает инструкцию, под которой есть кнопка в поддержку
# (плюс /support в меню команд). Старые подписи держим только как
# обработчики для клиентов со старой клавиатурой в кэше.
BTN_HELP_LEGACY = "📖 Инструкция"
BTN_SUPPORT = "💬 Поддержка"
BTN_ACTIVE_USERS = "👥 Активные юзеры"
BTN_STATUS = "📊 Статус"

BASE_KEYBOARD_ROWS = [
    # Без request_location=True: часть клиентов (например, macOS-версии)
    # такую кнопку просто игнорируют — нажатие не доходит до бота вообще.
    # Обычная текстовая кнопка + обработчик с инструкцией работают везде,
    # а саму геопозицию клиент пришлёт через меню вложений.
    [KeyboardButton(text=BTN_LOCATION), KeyboardButton(text=BTN_EVENTS)],
    # BTN_REPEAT («Повторить») с нижней клавиатуры убрали: она дублировала
    # инлайн-кнопку «Перестроить маршрут» на карточке маршрута и команду
    # /repeat. Сама кнопка и обработчик остались для старых клавиатур.
    [KeyboardButton(text=BTN_MAP), KeyboardButton(text=BTN_HELP)],
]


def _build_keyboard(extra_rows=()) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[*BASE_KEYBOARD_ROWS, *extra_rows],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Куда едем? Или: Откуда -> Куда",
    )


MAIN_KEYBOARD = _build_keyboard()
ADMIN_KEYBOARD = _build_keyboard([[KeyboardButton(text=BTN_ACTIVE_USERS), KeyboardButton(text=BTN_STATUS)]])

USER_LABELS: dict[int, str] = {}
# Кому админу уже приходило «Новый пользователь». Намеренно не чистим
# в _purge_user_data: вернувшийся после удаления/блокировки юзер не
# должен снова приходить как новый. Персистится в notified_users (SQLite)
# и в Telegram-снепшоте, чтобы переживать редеплои с эфемерной БД.
_NOTIFIED_NEW_USERS: set[int] = set()
USER_ORIGIN_META: dict[int, dict] = {}
WAITING_SUPPORT_USERS: set[int] = set()
SUPPORT_REPLY_TARGETS: dict[int, int] = {}
ADMIN_ACTIVE_REPLY_TARGET: dict[int, int] = {}

HELP = (
    "🛡 <b>Навигатор объезда</b>\n"
    "Строю маршруты в обход свежих отметок ТЦК, патрулей ТЦК и блокпостов из городских чатов.\n\n"
    "<b>Как построить маршрут</b>\n"
    "1️⃣ <b>В одно касание от вас</b>\n"
    "Нажмите <b>📍 Моя геопозиция</b> внизу и пришлите геопозицию через 📎-скрепку (или отправьте Live Location), затем напишите, куда едете. Текстом тоже можно: после кнопки напишите адрес, откуда едете, — бот запомнит его и спросит, куда.\n\n"
    "2️⃣ <b>Одной строкой</b> — напишите откуда и куда простыми словами:\n"
    "• <code>Преображенская 24 -&gt; Аркадия</code>\n"
    "• <code>Преображенская 24 на Аркадию</code>\n"
    "• <code>от Привоза до парка Шевченко</code>\n\n"
    "3️⃣ <b>Сохранённые места, карта и радиус</b>\n"
    "• <code>/home адрес</code> и <code>/work адрес</code> — сохранить дом и работу (потом можно писать <code>домой</code> или <code>дом -&gt; работа</code>).\n"
    "• Под картой можно менять радиус объезда (200м / 350м / 500м), строить обратный путь и открывать интерактивную карту.\n"
    "• <code>/alerts</code> — включить или отключить уведомления о свежих отметках на недавнем маршруте.\n\n"
    "<b>Команды</b>\n"
    "📡 <code>/events</code> — карта и пронумерованный список отметок\n"
    "💬 <code>/support</code> — написать разработчику\n\n"
    "⚠️ <i>Данные берутся из городских чатов и могут устаревать или быть неточными.</i>"
)

KIND_RU = {"van": "микроавтобус (ТЦК)", "patrol": "патруль ТЦК", "checkpoint": "блокпост"}
PREFIX_STOP_WORDS = {"тц", "жк", "бц", "ул", "пр", "пер", "пл", "ст", "мкр"}
HOME_ALIASES = {"дом", "домой", "додому", "дім", "хата"}
WORK_ALIASES = {"работа", "на работу", "робота", "на роботу", "офис", "офіс"}
RADIUS_PRESETS = (200, 350, 500)


def _is_access_allowed(user_id: int | None) -> bool:
    if not config.RESTRICT_TO_ALLOWED_USER:
        return True
    return bool(config.ALLOWED_USER_ID and user_id == config.ALLOWED_USER_ID)


def _is_admin(user_id: int | None) -> bool:
    return bool(config.ALLOWED_USER_ID and user_id == config.ALLOWED_USER_ID)


def _ago(ts: float, now: float | None = None) -> str:
    cur = now if now is not None else time.time()
    m = max(0, int((cur - ts) // 60))
    return f"{m} мин назад" if m < 60 else f"{m // 60} ч {m % 60} мин назад"


def _freshness_dot(ts: float, now: float | None = None) -> str:
    cur = now if now is not None else time.time()
    m = max(0.0, (cur - ts) / 60.0)
    if m <= 15.0:
        return "🔴"
    if m <= 40.0:
        return "🟠"
    return "⚪"


def _line(e, coords=None, index: int | None = None, now: float | None = None) -> str:
    dist_info = ""
    if coords:
        dist_m = round(min_dist_to_polyline_m(e.lat, e.lon, coords))
        dist_info = f", ~{dist_m} м от пути"
    conf = getattr(e, "confirmations", 1)
    conf_info = f", подтв. ×{conf}" if conf > 1 else ""
    dot = _freshness_dot(e.ts, now)
    prefix = f"{index}. " if index is not None else "• "
    return f"{prefix}{dot} {_ago(e.ts, now)} — {e.place} ({KIND_RU.get(e.kind, e.kind)}{dist_info}{conf_info})"


def _format_user(user) -> str:
    if user is None:
        return "неизвестный пользователь"
    full_name = (
        getattr(user, "full_name", None)
        or " ".join(part for part in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if part)
        or "Без имени"
    )
    username = getattr(user, "username", None)
    handle = f"@{username}, " if username else ""
    return f"{full_name} ({handle}id: {user.id})"


def _keyboard_for_user(user_id: int | None) -> ReplyKeyboardMarkup:
    if _is_admin(user_id):
        return ADMIN_KEYBOARD
    return MAIN_KEYBOARD


def _interactive_map_button(user_id: int | None = None) -> InlineKeyboardButton | None:
    if not config.WEBAPP_URL.startswith("https://"):
        return None
    map_url = append_map_token(config.WEBAPP_URL, user_id, config.BOT_TOKEN)
    return InlineKeyboardButton(text="🗺 Открыть интерактивную карту", web_app=WebAppInfo(url=map_url))


def _interactive_map_markup(user_id: int | None = None) -> InlineKeyboardMarkup | None:
    btn = _interactive_map_button(user_id)
    if btn is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[btn]])


_MENU_BUTTON_SET_AT: dict[int, float] = {}


async def _setup_user_menu_map_button(bot_obj, user_id: int | None):
    # Кнопка меню (☰) с WebApp открывает карту в один тап — в отличие от
    # reply-клавиатуры, которая умеет только слать текст боту. URL на
    # юзера персональный (токен на 24 ч), поэтому ставим per-chat кнопку
    # и обновляем не чаще раза в 20 часов на юзера.
    if bot_obj is None or user_id is None:
        return
    if not config.WEBAPP_URL.startswith("https://"):
        return
    now_mono = time.monotonic()
    prev = _MENU_BUTTON_SET_AT.get(user_id, 0.0)
    if prev and now_mono - prev < 20 * 3600:
        return
    try:
        url = append_map_token(config.WEBAPP_URL, user_id, config.BOT_TOKEN)
        await bot_obj.set_chat_menu_button(
            chat_id=user_id,
            menu_button=MenuButtonWebApp(text="🗺 Карта", web_app=WebAppInfo(url=url)),
        )
        _MENU_BUTTON_SET_AT[user_id] = now_mono
    except Exception as exc:
        log.warning("set_chat_menu_button(map) failed for %s: %s", user_id, type(exc).__name__)


def _build_events_markup(user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = []
    map_btn = _interactive_map_button(user_id)
    if map_btn is not None:
        rows.append([map_btn])
    rows.append([InlineKeyboardButton(text="🔄 Обновить отметки", callback_data="events:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_help_markup(user_id: int | None = None, has_saved_origin: bool = False) -> InlineKeyboardMarkup:
    rows = []
    map_btn = _interactive_map_button(user_id)
    if map_btn is not None:
        rows.append([map_btn])
    rows.append([InlineKeyboardButton(text="💬 Написать разработчику", callback_data="support:start")])
    if has_saved_origin:
        rows.append([InlineKeyboardButton(text="🗑 Сбросить точку «откуда»", callback_data="origin:clear")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _support_cancel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="support:cancel")]]
    )


def _origin_display_label(user_origins: dict, user_id: int | None) -> tuple[str, str]:
    if user_id is None or user_id not in user_origins:
        return "", ""
    lat, lon = user_origins[user_id]
    meta = USER_ORIGIN_META.get(user_id) or {}
    label = meta.get("label") or f"{lat:.4f}, {lon:.4f}"
    ts = meta.get("ts")
    age_part = f" ({_ago(ts)})" if ts else ""
    return label, f"{label}{age_part}"


def _monitoring_status_line(store=None, runtime_stats: dict | None = None) -> str:
    stats = runtime_stats or {}
    groups_count = (getattr(store, "groups_count", 0) if store is not None else 0) or len(config.GROUPS)
    last_msg_ts = stats.get("last_group_msg_ts") or (getattr(store, "last_message_ts", None) if store is not None else None)
    if last_msg_ts is not None:
        return f"📡 Мониторинг активен ({groups_count} чат.) • последнее сообщение {_ago(last_msg_ts)}"
    if groups_count:
        return f"📡 Мониторинг активен ({groups_count} чат.)"
    return ""


def _format_events_list(items: list, now: float | None = None) -> str:
    cur = now if now is not None else time.time()
    numbered_items = list(enumerate(items, start=1))
    checkpoints = [(idx, e) for idx, e in numbered_items if e.kind == "checkpoint"]
    others = [(idx, e) for idx, e in numbered_items if e.kind != "checkpoint"]
    sections = []
    if checkpoints:
        sections.append("🧱 Блокпосты (за 1 ч):\n" + "\n".join(_line(e, index=idx, now=cur) for idx, e in checkpoints))
    if others:
        sections.append("🚐 ТЦК и патрули ТЦК (за 30 мин):\n" + "\n".join(_line(e, index=idx, now=cur) for idx, e in others))
    full_text = "\n\n".join(sections)
    if len(full_text) <= 3900:
        return full_text
    return full_text[:3880].rsplit("\n", 1)[0] + "\n…"


async def _clear_support_mode(user_id: int | None, state: FSMContext | None):
    # Заодно снимает ожидание адреса «откуда» (OriginTextState):
    # любой другой обработчик через этот хелпер отменяет оба режима.
    if user_id is not None:
        WAITING_SUPPORT_USERS.discard(user_id)
    if state is not None:
        try:
            current = await state.get_state()
            if current in (SupportState.waiting_message.state, OriginTextState.waiting_address.state):
                await state.clear()
        except Exception:
            pass


async def _is_awaiting_origin_address(state: FSMContext | None) -> bool:
    if state is None:
        return False
    try:
        return await state.get_state() == OriginTextState.waiting_address.state
    except Exception:
        return False


async def _is_in_support_mode(user_id: int | None, state: FSMContext | None) -> bool:
    if user_id is not None and user_id in WAITING_SUPPORT_USERS:
        return True
    if state is not None:
        try:
            return await state.get_state() == SupportState.waiting_message.state
        except Exception:
            return False
    return False


async def _purge_user_data(
    user_id: int | None,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_places: dict | None = None,
    user_radii: dict | None = None,
    user_alerts: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
):
    if user_id is None:
        return
    user_origins.pop(user_id, None)
    USER_ORIGIN_META.pop(user_id, None)
    known_users.discard(user_id)
    USER_LABELS.pop(user_id, None)
    WAITING_SUPPORT_USERS.discard(user_id)
    if user_places is not None:
        user_places.pop(user_id, None)
    if user_radii is not None:
        user_radii.pop(user_id, None)
    if user_alerts is not None:
        user_alerts.pop(user_id, None)
    if last_route_requests is not None:
        last_route_requests.pop(user_id, None)
    if active_route_watches is not None:
        active_route_watches.pop(user_id, None)
    if storage is not None:
        await storage.delete_user(user_id)


async def _notify_admin(bot, text: str, reply_markup=None):
    if not config.ALLOWED_USER_ID or bot is None:
        return None
    try:
        kwargs = {"reply_markup": reply_markup} if reply_markup is not None else {}
        return await bot.send_message(config.ALLOWED_USER_ID, text[:4000], **kwargs)
    except Exception as exc:
        log.warning("admin notify failed: %s", type(exc).__name__)
        return None


async def report_user_error_to_admin(bot, user, stage: str, error_text: str, user_input: str | None = None):
    if not config.ALLOWED_USER_ID or bot is None:
        return
    lines = [
        "🚨 Ошибка в боте у пользователя:",
        f"Пользователь: {_format_user(user)}",
        f"Этап: {stage}",
    ]
    if user_input:
        lines.append(f"Запрос: {str(user_input).strip()[:300]}")
    lines.append(f"Детали:\n{str(error_text).strip()[:2500]}")
    await _notify_admin(bot, "\n".join(lines))


async def _claim_new_user_notification(user_id: int, storage=None) -> bool:
    """Захватить право один раз сообщить админу про нового пользователя.

    True — это первый раз за всё время (надо сообщать), False — админ
    уже знает этого юзера: он в памяти, в SQLite или пришёл из снепшота.
    Захват атомарный через storage.mark_user_notified, чтобы параллельные
    апдейты одного юзера не плодили дубли.
    """
    if user_id in _NOTIFIED_NEW_USERS:
        return False
    claimed = True
    marker = getattr(storage, "mark_user_notified", None) if storage is not None else None
    if marker is not None:
        try:
            claimed = bool(await marker(user_id))
        except Exception as exc:
            log.warning("mark_user_notified failed: %s", type(exc).__name__)
            claimed = True
    _NOTIFIED_NEW_USERS.add(user_id)
    return claimed


async def _notify_about_new_user(user, bot, storage=None) -> bool:
    if user is None or user.id == config.ALLOWED_USER_ID:
        return False
    if not await _claim_new_user_notification(user.id, storage=storage):
        return False
    await _notify_admin(bot, f"🆕 Новый пользователь:\n{_format_user(user)}")
    return True


async def _ensure_user_registered(user, bot, known_users: set, storage=None):
    if user is None:
        return
    label = _format_user(user)
    USER_LABELS[user.id] = label
    if storage is not None:
        await storage.upsert_user(user.id, label)
    was_known = user.id in known_users
    known_users.add(user.id)
    if was_known:
        # Юзер уже был в known_users (например, подгружен из БД при
        # старте): молча помечаем его уведомлённым, чтобы после purge
        # он не пришёл админу как новый. Пишем в storage один раз —
        # только пока его нет в реестре.
        if user.id not in _NOTIFIED_NEW_USERS:
            _NOTIFIED_NEW_USERS.add(user.id)
            marker = getattr(storage, "mark_user_notified", None) if storage is not None else None
            if marker is not None:
                try:
                    await marker(user.id)
                except Exception as exc:
                    log.warning("mark_user_notified failed: %s", type(exc).__name__)
        await _setup_user_menu_map_button(bot, user.id)
        return
    await _notify_about_new_user(user, bot, storage=storage)
    await _setup_user_menu_map_button(bot, user.id)


async def _handle_forbidden(user, bot, user_origins: dict, known_users: set, storage=None, **extra_dicts):
    if user is None:
        return
    # Тихо чистим данные: про блокировки/удаления админу отдельно не
    # сообщаем — нужно только первое «Новый пользователь».
    await _purge_user_data(user.id, user_origins, known_users, storage=storage, **extra_dicts)


async def _safe_chat_action(message: Message, action: str, user_origins: dict, known_users: set, storage=None, target_user=None) -> bool:
    actor = target_user or message.from_user
    try:
        await message.bot.send_chat_action(message.chat.id, action)
        return True
    except TelegramForbiddenError:
        await _handle_forbidden(actor, message.bot, user_origins, known_users, storage=storage)
        return False
    except TelegramAPIError as exc:
        log.warning("send_chat_action failed: %s", type(exc).__name__)
        await report_user_error_to_admin(message.bot, actor, "Индикатор действия", f"{type(exc).__name__}: {exc}")
        return True


async def _safe_answer(message: Message, text: str, user_origins: dict, known_users: set, storage=None, target_user=None, **kwargs):
    actor = target_user or message.from_user
    try:
        return await message.answer(text, **kwargs)
    except TelegramForbiddenError:
        await _handle_forbidden(actor, message.bot, user_origins, known_users, storage=storage)
        return None
    except TelegramAPIError as exc:
        log.warning("answer failed: %s", type(exc).__name__)
        await report_user_error_to_admin(message.bot, actor, "Отправка сообщения", f"{type(exc).__name__}: {exc}", text[:200])
        return None


async def _safe_edit_status(status_msg, text: str):
    if status_msg is None:
        return
    try:
        await status_msg.edit_text(text)
    except (TelegramAPIError, RuntimeError):
        pass


async def _safe_delete_status(status_msg):
    if status_msg is None:
        return
    try:
        await status_msg.delete()
    except (TelegramAPIError, RuntimeError):
        pass


async def _safe_answer_photo(
    message: Message,
    photo: BufferedInputFile,
    caption: str,
    user_origins: dict,
    known_users: set,
    storage=None,
    target_user=None,
    **kwargs,
) -> bool:
    actor = target_user or message.from_user
    try:
        await message.answer_photo(photo=photo, caption=caption, **kwargs)
        return True
    except TelegramForbiddenError:
        await _handle_forbidden(actor, message.bot, user_origins, known_users, storage=storage)
        return False
    except TelegramAPIError as exc:
        log.warning("answer_photo failed: %s", type(exc).__name__)
        await report_user_error_to_admin(message.bot, actor, "Отправка фото", f"{type(exc).__name__}: {exc}")
        return False


def google_link(origin, dest, coords, with_waypoints: bool, baseline_coords=None) -> str:
    url = (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={origin[0]:.5f},{origin[1]:.5f}&destination={dest[0]:.5f},{dest[1]:.5f}&travelmode=driving"
    )
    if with_waypoints:
        wps = select_detour_waypoints(origin, dest, coords, baseline_coords=baseline_coords, max_points=3)
        if wps:
            url += "&waypoints=" + quote("|".join(f"{a:.5f},{b:.5f}" for a, b in wps), safe=",")
    return url


def waze_link(dest) -> str:
    return f"https://waze.com/ul?ll={dest[0]:.5f},{dest[1]:.5f}&navigate=yes"


def apple_maps_link(origin, dest) -> str:
    return f"https://maps.apple.com/?saddr={origin[0]:.5f},{origin[1]:.5f}&daddr={dest[0]:.5f},{dest[1]:.5f}&dirflg=d"


def _route_inline_markup(
    user_id: int | None,
    origin,
    dest,
    coords,
    detoured: bool,
    radius_m: int,
    baseline_coords=None,
    used_saved_origin: bool = False,
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="📍 Google Maps",
                url=google_link(origin, dest, coords, with_waypoints=detoured, baseline_coords=baseline_coords),
            ),
            InlineKeyboardButton(text="🚗 Waze", url=waze_link(dest)),
            InlineKeyboardButton(text="🍎 Apple Maps", url=apple_maps_link(origin, dest)),
        ],
        [
            InlineKeyboardButton(text="🔄 Перестроить", callback_data="route:rebuild"),
            InlineKeyboardButton(text="⇄ Обратно", callback_data="route:reverse"),
        ],
        [
            InlineKeyboardButton(
                text=(f"• {r}м •" if r == radius_m else f"{r}м"),
                callback_data=f"route:rad:{r}",
            )
            for r in RADIUS_PRESETS
        ],
    ]
    extra_row = []
    if config.WEBAPP_URL.startswith("https://"):
        map_url = append_map_token(
            config.WEBAPP_URL,
            user_id,
            config.BOT_TOKEN,
            params={"route": "1"},
        )
        extra_row.append(InlineKeyboardButton(text="🗺 Маршрут на карте", web_app=WebAppInfo(url=map_url)))
    if used_saved_origin:
        extra_row.append(InlineKeyboardButton(text="🗑 Сбросить старт", callback_data="origin:clear"))
    if extra_row:
        rows.append(extra_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
async def on_my_chat_member(
    event: ChatMemberUpdated,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_places: dict | None = None,
    user_radii: dict | None = None,
    user_alerts: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
):
    chat_type = getattr(event.chat, "type", "private")
    if chat_type != "private":
        return
    user = event.from_user
    if user is None or not _is_access_allowed(user.id):
        return
    old_status = getattr(event.old_chat_member, "status", None)
    new_status = getattr(event.new_chat_member, "status", None)

    if new_status in {"kicked", "left"}:
        await _purge_user_data(
            user.id,
            user_origins,
            known_users,
            storage=storage,
            user_places=user_places,
            user_radii=user_radii,
            user_alerts=user_alerts,
            last_route_requests=last_route_requests,
            active_route_watches=active_route_watches,
        )
        # Про блокировку/удаление админу не сообщаем: данные просто
        # вычищены выше, а вернувшийся юзер не придёт как новый
        # (реестр уведомлённых purge не трогает).
    elif new_status == "member" and old_status in {"kicked", "left", None}:
        await _ensure_user_registered(user, event.bot, known_users, storage=storage)


@router.error()
async def on_router_error(event: ErrorEvent, bot: Bot | None = None):
    exc = event.exception
    update = event.update
    msg = getattr(update, "message", None)
    cb = getattr(update, "callback_query", None)
    if msg is None and cb is not None:
        msg = cb.message
    user = (getattr(update.message, "from_user", None) if getattr(update, "message", None) else None) or (
        cb.from_user if cb is not None else None
    )
    bot_obj = bot or getattr(update, "bot", None) or (getattr(msg, "bot", None) if msg is not None else None)
    user_input = None
    if getattr(update, "message", None) and update.message.text:
        user_input = update.message.text
    elif cb is not None and cb.data:
        user_input = f"callback:{cb.data}"
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-1500:]
    log.exception("unhandled router error", exc_info=exc)
    await report_user_error_to_admin(
        bot_obj,
        user,
        "Непредвиденное исключение",
        f"{type(exc).__name__}: {exc}\n\n{tb}",
        user_input=user_input,
    )
    if not isinstance(exc, TelegramForbiddenError):
        if cb is not None:
            try:
                await cb.answer("Произошла ошибка. Разработчик уже уведомлён.", show_alert=True)
            except Exception:
                pass
        elif msg is not None:
            try:
                await msg.answer("⚠️ Произошла внутренняя ошибка. Информация уже передана разработчику.")
            except Exception:
                pass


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


def _extract_support_target_sync(reply_msg) -> int | None:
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


async def _extract_support_target(reply_msg, storage=None) -> int | None:
    found = _extract_support_target_sync(reply_msg)
    if found is not None:
        return found
    reply_id = getattr(reply_msg, "message_id", None)
    if storage is not None and reply_id is not None:
        return await storage.get_support_target(reply_id)
    return None


async def _try_handle_admin_reply(message: Message, user_origins: dict, known_users: set, storage=None) -> bool:
    user_id = message.from_user.id if message.from_user else None
    if not _is_admin(user_id):
        return False
    target_user_id = await _extract_support_target(getattr(message, "reply_to_message", None), storage=storage)
    used_active_mode = False
    if target_user_id is None and user_id in ADMIN_ACTIVE_REPLY_TARGET:
        target_user_id = ADMIN_ACTIVE_REPLY_TARGET.get(user_id)
        used_active_mode = True
    if target_user_id is None:
        return False
    reply_text = (message.text or "").strip()
    if not reply_text:
        return True
    try:
        await message.bot.send_message(target_user_id, f"💬 Ответ разработчика:\n\n{reply_text}")
    except TelegramForbiddenError:
        if used_active_mode:
            ADMIN_ACTIVE_REPLY_TARGET.pop(user_id, None)
        await _purge_user_data(target_user_id, user_origins, known_users, storage=storage)
        await _safe_answer(
            message,
            "🔴 Не удалось отправить: пользователь заблокировал бота.",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=ADMIN_KEYBOARD,
        )
        return True
    except TelegramAPIError as exc:
        log.warning("support reply failed: %s", type(exc).__name__)
        await _safe_answer(
            message,
            f"Не удалось отправить ответ пользователю: {type(exc).__name__}",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=ADMIN_KEYBOARD,
        )
        return True
    if used_active_mode:
        ADMIN_ACTIVE_REPLY_TARGET.pop(user_id, None)
    await _safe_answer(
        message,
        "✅ Ответ отправлен пользователю.",
        user_origins,
        known_users,
        storage=storage,
        reply_markup=ADMIN_KEYBOARD,
    )
    return True


async def _resolve(http, place: str, cache, storage=None, user_id: int | None = None, user_places: dict | None = None) -> tuple[tuple | None, str]:
    clean_lower = " ".join((place or "").strip().lower().split())
    if user_id is not None and user_places is not None:
        saved = user_places.get(user_id, {})
        if clean_lower in HOME_ALIASES and "home" in saved:
            lat, lon, label = saved["home"]
            return (lat, lon, label), f"🏠 {label}"
        if clean_lower in WORK_ALIASES and "work" in saved:
            lat, lon, label = saved["work"]
            return (lat, lon, label), f"💼 {label}"

    pos, err1 = await geocode_detailed(http, place, cache, storage=storage)
    if pos:
        return pos, short_place_label(pos[2], fallback=place)
    normalized = await normalize_place(place, http=http, storage=storage)
    if normalized and normalized != place:
        pos, err2 = await geocode_detailed(http, normalized, cache, storage=storage)
        if pos:
            return pos, short_place_label(pos[2], fallback=normalized)
        return None, f"{place} -> {normalized} ({err2})"
    return None, f"{place} ({err1}; Gemini: '{normalized or 'пусто'}')"


class _BotChatTarget:
    def __init__(self, bot: Bot, user):
        self.bot = bot
        self.from_user = user
        self.chat = SimpleNamespace(id=user.id)

    async def answer(self, text: str, **kwargs):
        return await self.bot.send_message(self.chat.id, text, **kwargs)

    async def answer_photo(self, photo: BufferedInputFile, caption: str | None = None, **kwargs):
        return await self.bot.send_photo(self.chat.id, photo=photo, caption=caption, **kwargs)


async def build_and_send_route_for_user(
    bot: Bot,
    user,
    origin: tuple[float, float],
    dest: tuple[float, float],
    origin_label: str,
    dest_label: str,
    store,
    http,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    used_saved_origin: bool = True,
) -> tuple[bool, str]:
    target = _BotChatTarget(bot, user)
    return await _execute_and_send_route(
        target,
        user.id,
        origin,
        dest,
        origin_label,
        dest_label,
        store,
        http,
        user_origins,
        known_users,
        storage=storage,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        target_user=user,
        used_saved_origin=used_saved_origin,
    )


async def _execute_and_send_route(
    message: Message,
    user_id: int | None,
    origin: tuple[float, float],
    dest: tuple[float, float],
    origin_label: str,
    dest_label: str,
    store,
    http,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    radius_override: int | None = None,
    status_msg=None,
    target_user=None,
    used_saved_origin: bool = False,
) -> tuple[bool, str]:
    actor = target_user or message.from_user
    radius_m = int(
        radius_override
        or (user_radii.get(user_id) if (user_id is not None and user_radii) else None)
        or config.AVOID_RADIUS_M
    )
    await _flush_pending_group_messages(store)
    active_events = store.active()
    try:
        res = await build_route(http, origin, dest, active_events, radius_m=radius_m)
    except RouteError as exc:
        await _safe_delete_status(status_msg)
        err_str = str(exc)
        await report_user_error_to_admin(
            message.bot,
            actor,
            "Построение маршрута",
            err_str,
            user_input=f"{origin_label} -> {dest_label}",
        )
        await _safe_answer(message, err_str, user_origins, known_users, storage=storage, target_user=actor)
        return False, err_str

    r, b = res.route, res.baseline
    km, mins = r.distance_m / 1000, round(r.duration_s / 60)
    now = time.time()
    route_header = f"📍 А: {origin_label}\n🏁 Б: {dest_label}"

    if not res.hits:
        status_title = f"🟢 На пути отметок нет (радиус {radius_m}м) • {km:.1f} км, ~{mins} мин"
        details_block = ""
    elif res.detoured and not res.still:
        extra = round((r.duration_s - b.duration_s) / 60)
        status_title = f"🟢 Объезд найден (радиус {radius_m}м) • {km:.1f} км, ~{mins} мин ({extra:+d} мин к прямому)"
        details_block = "Обхожу:\n" + "\n".join(_line(e, now=now) for e in res.hits)
    elif res.detoured and res.still:
        extra = round((r.duration_s - b.duration_s) / 60)
        bypassed = [e for e in res.hits if e not in res.still]
        parts = []
        if bypassed:
            parts.append("Обошёл:\n" + "\n".join(_line(e, now=now) for e in bypassed))
        parts.append("Рядом с объездом:\n" + "\n".join(_line(e, r.coords, now=now) for e in res.still))
        status_title = f"🟡 Частичный объезд (радиус {radius_m}м) • {km:.1f} км, ~{mins} мин ({extra:+d} мин к прямому)"
        details_block = "\n".join(parts)
    else:
        status_title = f"🔴 Объехать не удалось (радиус {radius_m}м) • {km:.1f} км, ~{mins} мин"
        details_block = "Рядом с маршрутом:\n" + "\n".join(_line(e, r.coords, now=now) for e in (res.still or res.hits))

    short_summary = f"{status_title}\n{route_header}"
    if details_block:
        body = f"{short_summary}\n\n{details_block}\n\n⚠️ Данные из чатов могут быть неточными."
    else:
        body = f"{short_summary}\n\n⚠️ Данные из чатов могут быть неточными."

    inline_kb = _route_inline_markup(
        user_id,
        origin,
        dest,
        r.coords,
        res.detoured,
        radius_m,
        baseline_coords=b.coords,
        used_saved_origin=used_saved_origin,
    )
    map_img = await render_route_map(http, origin, dest, res, active_events, radius_m)
    if not map_img:
        await report_user_error_to_admin(
            message.bot,
            actor,
            "Отрисовка карты маршрута",
            "render_route_map вернул None",
            user_input=f"{origin_label} -> {dest_label}",
        )

    if map_img:
        await _safe_edit_status(status_msg, "📤 Отправляю карту...")
        if not await _safe_chat_action(message, "upload_photo", user_origins, known_users, storage=storage, target_user=actor):
            await _safe_delete_status(status_msg)
            return False, "forbidden"
        photo = BufferedInputFile(map_img, filename="route.jpg")
        if len(body) <= 1024:
            delivered = await _safe_answer_photo(message, photo, body, user_origins, known_users, storage=storage, target_user=actor, reply_markup=inline_kb)
        else:
            compact_caption = (
                f"{short_summary}\n\n"
                f"📋 Отметок в обходе/рядом: {len(res.hits)} (подробный список ниже)\n"
                "⚠️ Данные из чатов могут быть неточными."
            )[:1024]
            delivered = await _safe_answer_photo(message, photo, compact_caption, user_origins, known_users, storage=storage, target_user=actor, reply_markup=inline_kb)
            if delivered:
                details_only = body.split("\n\n", 1)[1] if "\n\n" in body else body
                await _safe_answer(
                    message,
                    details_only[:4000],
                    user_origins,
                    known_users,
                    storage=storage,
                    target_user=actor,
                    disable_web_page_preview=True,
                )
    else:
        delivered = await _safe_answer(
            message, body[:4000], user_origins, known_users, storage=storage,
            target_user=actor, disable_web_page_preview=True, reply_markup=inline_kb,
        )
    await _safe_delete_status(status_msg)
    if not delivered:
        return False, "Не удалось отправить маршрут в Telegram."

    if last_route_requests is not None and user_id is not None:
        last_route_requests[user_id] = {
            "origin": origin,
            "dest": dest,
            "origin_label": origin_label,
            "dest_label": dest_label,
            "used_saved_origin": used_saved_origin,
        }

    if active_route_watches is not None and user_id is not None:
        active_route_watches[user_id] = {
            "coords": res.route.coords,
            "dest_label": dest_label,
            "radius_m": radius_m,
            "created_ts": time.time(),
            "alerted": set(),
        }

    # Снимок последнего маршрута для интерактивной карты: кнопка под
    # мини-картой открывает /map?route=1, и страница сразу рисует этот маршрут.
    if last_route_requests is not None and user_id is not None:
        last_route_requests[user_id]["route_view"] = {
            "origin": {"lat": origin[0], "lon": origin[1]},
            "destination": {"lat": dest[0], "lon": dest[1]},
            "origin_label": origin_label,
            "dest_label": dest_label,
            "radius_m": radius_m,
            "distance_m": res.route.distance_m,
            "duration_s": res.route.duration_s,
            "detoured": res.detoured,
            "hits_count": len(res.hits),
            "still_count": len(res.still),
            "route_coords": res.route.coords,
            "baseline_coords": res.baseline.coords,
            "google_url": google_link(
                origin,
                dest,
                res.route.coords,
                with_waypoints=res.detoured,
                baseline_coords=res.baseline.coords,
            ),
            "waze_url": waze_link(dest),
        }

    return True, ""


@router.message(Command("start"))
@router.message(Command("help"))
@router.message(F.text == BTN_HELP)
@router.message(F.text == BTN_HELP_LEGACY)
async def on_help(
    message: Message,
    user_origins: dict,
    known_users: set,
    state: FSMContext | None = None,
    storage=None,
    store=None,
    runtime_stats: dict | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)
    if _is_admin(user_id):
        ADMIN_ACTIVE_REPLY_TARGET.pop(user_id, None)

    extra_lines = []
    status_line = _monitoring_status_line(store, runtime_stats)
    if status_line:
        extra_lines.append(html.escape(status_line))
    _, origin_full = _origin_display_label(user_origins, user_id)
    if origin_full:
        extra_lines.append(f"📍 Точка старта: <b>{html.escape(origin_full)}</b>")
    text = HELP if not extra_lines else f"{HELP}\n\n" + "\n".join(extra_lines)

    await _safe_answer(
        message,
        text,
        user_origins,
        known_users,
        storage=storage,
        parse_mode="HTML",
        reply_markup=_keyboard_for_user(user_id),
    )
    inline_kb = _build_help_markup(user_id=user_id, has_saved_origin=bool(origin_full))
    if inline_kb.inline_keyboard:
        await _safe_answer(
            message,
            "Быстрые действия:",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=inline_kb,
        )


async def _enter_support_mode(
    message: Message,
    user_id: int | None,
    user_origins: dict,
    known_users: set,
    state: FSMContext | None = None,
    storage=None,
    target_user=None,
):
    if user_id is not None:
        WAITING_SUPPORT_USERS.add(user_id)
    if state is not None:
        await state.set_state(SupportState.waiting_message)
    await _safe_answer(
        message,
        "✍️ Введите сообщение, оно отправится разработчику, и он вам ответит.",
        user_origins,
        known_users,
        storage=storage,
        target_user=target_user,
        reply_markup=_support_cancel_markup(),
    )


@router.message(Command("support"))
@router.message(F.text == BTN_SUPPORT)
async def on_support(message: Message, user_origins: dict, known_users: set, state: FSMContext | None = None, storage=None):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _enter_support_mode(message, user_id, user_origins, known_users, state=state, storage=storage)


@router.callback_query(F.data == "support:start")
async def on_support_start_callback(
    callback: CallbackQuery,
    user_origins: dict,
    known_users: set,
    state: FSMContext | None = None,
    storage=None,
):
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_access_allowed(user_id):
        await callback.answer("Недоступно")
        return
    await _ensure_user_registered(callback.from_user, callback.bot, known_users, storage=storage)
    if callback.message is not None:
        await _enter_support_mode(
            callback.message,
            user_id,
            user_origins,
            known_users,
            state=state,
            storage=storage,
            target_user=callback.from_user,
        )
    await callback.answer()


@router.message(Command("cancel"))
async def on_cancel(message: Message, user_origins: dict, known_users: set, state: FSMContext | None = None, storage=None):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _clear_support_mode(user_id, state)
    if _is_admin(user_id):
        ADMIN_ACTIVE_REPLY_TARGET.pop(user_id, None)
    await _safe_answer(
        message,
        "Действие отменено.",
        user_origins,
        known_users,
        storage=storage,
        reply_markup=_keyboard_for_user(user_id),
    )


@router.callback_query(F.data == "support:cancel")
async def on_support_cancel_callback(callback: CallbackQuery, state: FSMContext | None = None):
    user_id = callback.from_user.id if callback.from_user else None
    await _clear_support_mode(user_id, state)
    await callback.answer("Отменено")
    if callback.message is not None:
        try:
            await callback.message.edit_text("❌ Обращение в поддержку отменено. Можно строить маршрут.")
        except TelegramAPIError:
            pass


@router.callback_query(F.data.startswith("adm_reply:"))
async def on_admin_reply_callback(callback: CallbackQuery):
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_admin(user_id):
        await callback.answer("Доступно только администратору", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    if action == "cancel":
        ADMIN_ACTIVE_REPLY_TARGET.pop(user_id, None)
        if callback.message is not None:
            try:
                await callback.message.edit_text("❌ Ответ пользователю отменён.")
            except TelegramAPIError:
                pass
        await callback.answer("Отменено")
        return
    try:
        target_uid = int(action)
    except ValueError:
        await callback.answer("Неверный адресат", show_alert=True)
        return
    ADMIN_ACTIVE_REPLY_TARGET[user_id] = target_uid
    label = USER_LABELS.get(target_uid, f"id: {target_uid}")
    if callback.message is not None:
        cancel_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="adm_reply:cancel")]]
        )
        await callback.message.answer(
            f"✍️ Введите ответ для {label}.\nСледующее ваше сообщение отправится пользователю.",
            reply_markup=cancel_kb,
        )
    await callback.answer()


@router.callback_query(F.data == "origin:clear")
async def on_origin_clear_callback(callback: CallbackQuery, user_origins: dict, storage=None):
    user_id = callback.from_user.id if callback.from_user else None
    if user_id is not None:
        if storage is not None:
            await storage.set_user_origin(user_id, None, None)
        user_origins.pop(user_id, None)
        USER_ORIGIN_META.pop(user_id, None)
    await callback.answer("Точка старта сброшена")
    if callback.message is not None:
        try:
            await callback.message.answer(
                "🗑 Сохранённая точка старта сброшена. Нажмите «📍 Моя геопозиция» или укажите оба адреса (Откуда -> Куда).",
                reply_markup=_keyboard_for_user(user_id),
            )
        except TelegramAPIError:
            pass


async def _flush_pending_group_messages(store):
    # main.py вешает форс-флаш буфера живых сообщений на store.flush_pending:
    # перед показом отметок/маршрута доразбираем накопленное, чтобы не
    # отвечать устаревшим состоянием. Без хука (тесты) — no-op.
    flush = getattr(store, "flush_pending", None)
    if flush is None:
        return
    try:
        await flush()
    except Exception:
        pass


async def _send_events_overview(
    message: Message,
    user,
    store,
    user_origins: dict,
    known_users: set,
    http=None,
    storage=None,
    runtime_stats: dict | None = None,
):
    user_id = user.id if user else None
    kb = _keyboard_for_user(user_id)
    events_markup = _build_events_markup(user_id)
    await _flush_pending_group_messages(store)
    items = store.active_overview() if hasattr(store, "active_overview") else store.active()
    status_line = _monitoring_status_line(store, runtime_stats)

    if not items:
        empty_text = "✅ Активных отметок нет."
        if runtime_stats is not None and not runtime_stats.get("warmup_done", False):
            empty_text += "\n⏳ Первичный разбор истории чата ещё идёт — нажмите «Обновить отметки» через минуту."
        if status_line:
            empty_text += f"\n\n{status_line}"
        await _safe_answer(
            message,
            empty_text,
            user_origins,
            known_users,
            storage=storage,
            target_user=user,
            reply_markup=events_markup,
        )
        return

    now = time.time()
    ordered_items, _ = prepare_overview_events(list(items), (config.CITY_LAT, config.CITY_LON))
    display_items = ordered_items or list(items)
    list_text = _format_events_list(display_items, now=now)

    tck_count = sum(1 for e in items if e.kind != "checkpoint")
    cp_count = sum(1 for e in items if e.kind == "checkpoint")
    fresh_count = sum(1 for e in items if (now - e.ts) <= 15 * 60)
    summary = (
        f"🗺 Карта активных отметок: всего {len(items)} (ТЦК: {tck_count}, БП: {cp_count}; из них свежих <15м: {fresh_count})"
    )
    if status_line:
        summary += f"\n{status_line}"

    full_text = f"{summary}\n\n{list_text}" if status_line else list_text

    if http is None:
        await _safe_answer(
            message,
            full_text[:4000],
            user_origins,
            known_users,
            storage=storage,
            target_user=user,
            reply_markup=events_markup,
        )
        return

    # Список отдаём сразу (он уже готов), карту рендерим после него: пока
    # идёт рендер, в чате стоит служебное «генерирую карту», которое
    # удаляем, как только фото уйдёт. Раньше бот молча ждал рендер, и по
    # ощущениям «Активные отметки» просто зависали.
    await _safe_answer(
        message,
        full_text[:4000],
        user_origins,
        known_users,
        storage=storage,
        target_user=user,
        reply_markup=kb,
    )
    placeholder = await _safe_answer(
        message,
        "⏳ Генерирую карту отметок...",
        user_origins,
        known_users,
        storage=storage,
        target_user=user,
    )
    await _safe_chat_action(message, "upload_photo", user_origins, known_users, storage=storage, target_user=user)
    map_jpg = await render_events_map(
        http,
        items,
        config.AVOID_RADIUS_M,
        city_center=(config.CITY_LAT, config.CITY_LON),
    )
    try:
        await _safe_delete_status(placeholder)
    except Exception:
        pass
    if not map_jpg:
        await report_user_error_to_admin(message.bot, user, "Отрисовка карты отметок", "render_events_map вернул None")
        return
    await _safe_answer_photo(
        message,
        BufferedInputFile(map_jpg, filename="events.jpg"),
        summary[:1024],
        user_origins,
        known_users,
        storage=storage,
        target_user=user,
        reply_markup=events_markup,
    )


@router.message(Command("events"))
@router.message(F.text == BTN_EVENTS)
async def on_events(
    message: Message,
    store,
    user_origins: dict,
    known_users: set,
    http=None,
    state: FSMContext | None = None,
    storage=None,
    runtime_stats: dict | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)
    await _send_events_overview(
        message,
        message.from_user,
        store,
        user_origins,
        known_users,
        http=http,
        storage=storage,
        runtime_stats=runtime_stats,
    )


@router.message(Command("map"))
@router.message(F.text == BTN_MAP)
async def on_map(
    message: Message,
    store,
    user_origins: dict,
    known_users: set,
    storage=None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _flush_pending_group_messages(store)
    markup = _interactive_map_markup(user_id)
    if markup is None:
        await _safe_answer(
            message,
            "🗺 Интерактивная карта сейчас недоступна на сервере.\n"
            "Список активных отметок — кнопкой «📡 Активные отметки».",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=_keyboard_for_user(user_id),
        )
        return
    await _safe_answer(
        message,
        "🗺 Интерактивная карта активных отметок — нажмите кнопку ниже.\n"
        "Внутри: 🎯 — ваша геопозиция для маршрута, +/− — масштаб, тап по карте — точка назначения.\n"
        "После первого открытия карта также доступна в один тап по кнопке ☰ меню в этом чате.",
        user_origins,
        known_users,
        storage=storage,
        reply_markup=markup,
    )


@router.callback_query(F.data == "events:refresh")
async def on_events_refresh_callback(
    callback: CallbackQuery,
    store,
    user_origins: dict,
    known_users: set,
    http=None,
    storage=None,
    runtime_stats: dict | None = None,
):
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_access_allowed(user_id):
        await callback.answer("Недоступно")
        return
    await _ensure_user_registered(callback.from_user, callback.bot, known_users, storage=storage)
    await callback.answer("Обновляю отметки...")
    if callback.message is not None:
        await _send_events_overview(
            callback.message,
            callback.from_user,
            store,
            user_origins,
            known_users,
            http=http,
            storage=storage,
            runtime_stats=runtime_stats,
        )


@router.message(Command("alerts"))
async def on_alerts_toggle(
    message: Message,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_alerts: dict | None = None,
    state: FSMContext | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id) or user_id is None:
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)
    if user_alerts is None:
        return
    current = user_alerts.get(user_id, True)
    new_val = not current
    user_alerts[user_id] = new_val
    if storage is not None:
        await storage.set_user_preferences(user_id, alerts_enabled=new_val)
    status_text = (
        "🔔 Оповещения по вашему недавнему маршруту <b>включены</b>."
        if new_val
        else "🔕 Оповещения по маршруту <b>отключены</b>."
    )
    await _safe_answer(
        message,
        status_text,
        user_origins,
        known_users,
        storage=storage,
        parse_mode="HTML",
        reply_markup=_keyboard_for_user(user_id),
    )


async def _handle_saved_place_command(
    message: Message,
    slot: str,
    slot_ru: str,
    store,
    http,
    cache,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_places: dict | None = None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    state: FSMContext | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id) or user_id is None:
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)

    raw_text = (message.text or "").strip()
    parts = raw_text.split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""

    if arg:
        pos, info = await _resolve(http, arg, cache, storage=storage)
        if not pos:
            await _safe_answer(
                message,
                f"Не удалось найти адрес для «{slot_ru}»: {info}",
                user_origins,
                known_users,
                storage=storage,
            )
            return
        lat, lon, resolved_label = pos[0], pos[1], pos[2]
        if user_places is not None:
            user_places.setdefault(user_id, {})[slot] = (lat, lon, arg)
        if storage is not None:
            await storage.set_user_saved_place(user_id, slot, lat, lon, arg)
        await _safe_answer(
            message,
            f"✅ Сохранил точку «{slot_ru}»: {arg} ({resolved_label}).",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=_keyboard_for_user(user_id),
        )
        return

    saved = (user_places or {}).get(user_id, {}).get(slot)
    if not saved:
        cmd = "/home" if slot == "home" else "/work"
        await _safe_answer(
            message,
            f"Точка «{slot_ru}» ещё не задана. Напишите: <code>{cmd} улица и номер дома</code>",
            user_origins,
            known_users,
            storage=storage,
            parse_mode="HTML",
        )
        return

    saved_origin = user_origins.get(user_id)
    if not saved_origin:
        await _safe_answer(
            message,
            f"Точка «{slot_ru}» задана: {saved[2]}.\nПришлите геопозицию (или напишите «откуда -> {slot_ru.lower()}»), чтобы построить маршрут.",
            user_origins,
            known_users,
            storage=storage,
        )
        return

    status_msg = await _safe_answer(message, f"⏳ Строю маршрут до точки «{slot_ru}»...", user_origins, known_users, storage=storage)
    _, origin_full = _origin_display_label(user_origins, user_id)
    await _execute_and_send_route(
        message,
        user_id,
        saved_origin,
        (saved[0], saved[1]),
        origin_full or "Моя геопозиция",
        saved[2],
        store,
        http,
        user_origins,
        known_users,
        storage=storage,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        status_msg=status_msg,
        used_saved_origin=True,
    )


@router.message(Command("home"))
async def on_home_command(
    message: Message,
    store,
    http,
    cache,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_places: dict | None = None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    state: FSMContext | None = None,
):
    await _handle_saved_place_command(
        message,
        "home",
        "Дом",
        store,
        http,
        cache,
        user_origins,
        known_users,
        storage=storage,
        user_places=user_places,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        state=state,
    )


@router.message(Command("work"))
async def on_work_command(
    message: Message,
    store,
    http,
    cache,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_places: dict | None = None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    state: FSMContext | None = None,
):
    await _handle_saved_place_command(
        message,
        "work",
        "Работа",
        store,
        http,
        cache,
        user_origins,
        known_users,
        storage=storage,
        user_places=user_places,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        state=state,
    )


@router.message(Command("repeat"))
@router.message(F.text == BTN_REPEAT)
async def on_repeat_route(
    message: Message,
    store,
    http,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
    state: FSMContext | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id) or user_id is None:
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)
    last_req = (last_route_requests or {}).get(user_id)
    if not last_req:
        await _safe_answer(
            message,
            "Пока нет сохранённого маршрута. Постройте любой маршрут, и его можно будет повторять в один тап.",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=_keyboard_for_user(user_id),
        )
        return
    status_msg = await _safe_answer(message, "⏳ Обновляю маршрут по свежим отметкам...", user_origins, known_users, storage=storage)
    await _execute_and_send_route(
        message,
        user_id,
        last_req["origin"],
        last_req["dest"],
        last_req["origin_label"],
        last_req["dest_label"],
        store,
        http,
        user_origins,
        known_users,
        storage=storage,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        status_msg=status_msg,
        used_saved_origin=last_req.get("used_saved_origin", False),
    )


@router.callback_query(F.data == "route:rebuild")
@router.callback_query(F.data == "route:reverse")
@router.callback_query(F.data.startswith("route:rad:"))
async def on_route_action_callback(
    callback: CallbackQuery,
    store,
    http,
    user_origins: dict,
    known_users: set,
    storage=None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
):
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_access_allowed(user_id) or user_id is None:
        await callback.answer("Недоступно")
        return
    last_req = (last_route_requests or {}).get(user_id)
    if not last_req or callback.message is None:
        await callback.answer("Маршрут устарел, отправьте адреса заново", show_alert=True)
        return

    radius_override = None
    if callback.data.startswith("route:rad:"):
        try:
            radius_override = int(callback.data.split(":")[-1])
        except ValueError:
            radius_override = None
        if radius_override and user_radii is not None:
            user_radii[user_id] = radius_override
            if storage is not None:
                await storage.set_user_preferences(user_id, radius_m=radius_override)

    if callback.data == "route:reverse":
        origin = last_req["dest"]
        dest = last_req["origin"]
        origin_label = last_req["dest_label"]
        dest_label = last_req["origin_label"]
        used_saved_origin = False
        await callback.answer("Строю обратный маршрут...")
    else:
        origin = last_req["origin"]
        dest = last_req["dest"]
        origin_label = last_req["origin_label"]
        dest_label = last_req["dest_label"]
        used_saved_origin = last_req.get("used_saved_origin", False)
        await callback.answer("Перестраиваю...")

    status_msg = await _safe_answer(
        callback.message,
        "⏳ Перестраиваю маршрут...",
        user_origins,
        known_users,
        storage=storage,
        target_user=callback.from_user,
    )
    await _execute_and_send_route(
        callback.message,
        user_id,
        origin,
        dest,
        origin_label,
        dest_label,
        store,
        http,
        user_origins,
        known_users,
        storage=storage,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        radius_override=radius_override,
        status_msg=status_msg,
        target_user=callback.from_user,
        used_saved_origin=used_saved_origin,
    )


@router.message(F.text == BTN_ACTIVE_USERS)
async def on_active_users(message: Message, user_origins: dict, known_users: set, state: FSMContext | None = None, storage=None):
    user_id = message.from_user.id if message.from_user else None
    await _clear_support_mode(user_id, state)
    if not _is_admin(user_id):
        await _safe_answer(
            message,
            "Эта кнопка доступна только администратору.",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=_keyboard_for_user(user_id),
        )
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    other_ids = sorted(uid for uid in known_users if uid != config.ALLOWED_USER_ID)
    if not other_ids:
        await _safe_answer(
            message,
            "Активных пользователей пока нет.",
            user_origins,
            known_users,
            storage=storage,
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
        storage=storage,
        reply_markup=ADMIN_KEYBOARD,
    )


@router.message(Command("status"))
@router.message(F.text == BTN_STATUS)
async def on_status(
    message: Message,
    store,
    cache,
    user_origins: dict,
    known_users: set,
    storage=None,
    active_route_watches: dict | None = None,
    runtime_stats: dict | None = None,
    state: FSMContext | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    await _clear_support_mode(user_id, state)
    if not _is_admin(user_id):
        await _safe_answer(
            message,
            "Эта кнопка доступна только администратору.",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=_keyboard_for_user(user_id),
        )
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    stats = runtime_stats or {}
    tg_state = "🟢 подключён" if stats.get("telethon_connected", False) else "🔴 отключён"
    warmup_state = "✅ завершён" if stats.get("warmup_done", False) else "⏳ выполняется"
    last_msg_ts = stats.get("last_group_msg_ts")
    last_msg_str = _ago(last_msg_ts) if last_msg_ts else "ещё не было"
    await _flush_pending_group_messages(store)
    items = store.active()
    tck_cnt = sum(1 for e in items if e.kind != "checkpoint")
    bp_cnt = sum(1 for e in items if e.kind == "checkpoint")
    cache_len = len(cache) if cache is not None else 0
    provider_lines = [
        f"• {name}: ok={vals['ok']}, err={vals['err']}, 429={vals['rate_limit']}"
        for name, vals in PROVIDER_STATS.items()
    ]
    g_calls = GEMINI_STATS.get("calls", {})
    g_hits = GEMINI_STATS.get("cache_hits", {})
    g_sizes = gemini_text_cache_sizes()
    gemini_lines = [
        f"• Чат (extract / extract_batch): {g_calls.get('extract', 0)} / {g_calls.get('extract_batch', 0)}",
        f"• Адреса (normalize_place / extract_route_points): {g_calls.get('normalize_place', 0)} / {g_calls.get('extract_route_points', 0)}",
        f"• Текстовый кэш: hits normalize={g_hits.get('normalize_place', 0)}, route_points={g_hits.get('extract_route_points', 0)}; "
        f"записей в памяти normalize={g_sizes.get('normalize_place', 0)}, route_points={g_sizes.get('extract_route_points', 0)}",
        f"• Всего попыток к API: {sum(g_calls.values())}",
    ]
    report = (
        "📊 <b>Статус системы</b>\n"
        f"• Telethon: {tg_state}\n"
        f"• Прогрев истории: {warmup_state}\n"
        f"• Последнее сообщение из групп: {last_msg_str}\n"
        f"• Активные отметки: {len(items)} (ТЦК: {tck_cnt}, БП: {bp_cnt})\n"
        f"• Пользователей: {len(known_users)} (с точкой: {len(user_origins)}, алерты: {len(active_route_watches or {})})\n"
        f"• Кэш геокодера: {cache_len} (hits={CACHE_STATS['hits']}, misses={CACHE_STATS['misses']}, neg={CACHE_STATS['negative_hits']})\n\n"
        "<b>Провайдеры геокодера:</b>\n"
        + "\n".join(provider_lines)
        + "\n\n<b>Gemini (счётчики с запуска процесса):</b>\n"
        + "\n".join(gemini_lines)
    )
    await _safe_answer(
        message,
        report,
        user_origins,
        known_users,
        storage=storage,
        parse_mode="HTML",
        reply_markup=ADMIN_KEYBOARD,
    )


@router.message(Command("add"))
async def on_admin_add_event(
    message: Message,
    store,
    http,
    cache,
    user_origins: dict,
    known_users: set,
    storage=None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_admin(user_id):
        return
    raw_args = (message.text or "").split(maxsplit=1)
    if len(raw_args) < 2 or not raw_args[1].strip():
        await _safe_answer(
            message,
            "Использование: <code>/add [van|patrol|checkpoint] адрес</code>",
            user_origins,
            known_users,
            storage=storage,
            parse_mode="HTML",
        )
        return
    rest = raw_args[1].strip()
    tokens = rest.split(maxsplit=1)
    if tokens[0].lower() in {"van", "patrol", "checkpoint"} and len(tokens) == 2:
        kind = tokens[0].lower()
        place = tokens[1].strip()
    else:
        kind = "van"
        place = rest
    pos, err = await geocode_detailed(http, place, cache, storage=storage)
    if not pos:
        await _safe_answer(message, f"Не удалось найти место: {err}", user_origins, known_users, storage=storage)
        return
    ev = Event(time.time(), pos[0], pos[1], place, kind)
    async with store.write_lock:
        added = store.add(ev)
        if storage is not None:
            await storage.save_events(store.active())
    verb = "добавлена" if added else "обновлена"
    await _safe_answer(
        message,
        f"✅ Отметка {verb}: {html.escape(place)} ({KIND_RU.get(kind, kind)})",
        user_origins,
        known_users,
        storage=storage,
        parse_mode="HTML",
    )


@router.message(Command("remove"))
async def on_admin_remove_event(
    message: Message,
    store,
    http,
    cache,
    user_origins: dict,
    known_users: set,
    storage=None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_admin(user_id):
        return
    raw_args = (message.text or "").split(maxsplit=1)
    if len(raw_args) < 2 or not raw_args[1].strip():
        await _safe_answer(
            message,
            "Использование: <code>/remove адрес</code>",
            user_origins,
            known_users,
            storage=storage,
            parse_mode="HTML",
        )
        return
    place = raw_args[1].strip()
    pos, err = await geocode_detailed(http, place, cache, storage=storage)
    if not pos:
        await _safe_answer(message, f"Не удалось найти место: {err}", user_origins, known_users, storage=storage)
        return
    async with store.write_lock:
        removed = store.remove_near(pos[0], pos[1], 350)
        if storage is not None and removed > 0:
            await storage.save_events(store.active())
    await _safe_answer(message, f"🧹 Удалено отметок рядом с точкой: {removed}", user_origins, known_users, storage=storage)


@router.message(F.location)
async def on_location(
    message: Message,
    user_origins: dict,
    known_users: set,
    state: FSMContext | None = None,
    storage=None,
    http=None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)
    lat, lon = message.location.latitude, message.location.longitude
    label = await reverse_geocode(http, lat, lon) if http is not None else ""
    display_label = label or f"{lat:.4f}, {lon:.4f}"
    if user_id is not None:
        user_origins[user_id] = (lat, lon)
        USER_ORIGIN_META[user_id] = {"label": display_label, "ts": time.time()}
        if storage is not None:
            await storage.set_user_origin(user_id, lat, lon)
    rows = []
    map_btn = _interactive_map_button(user_id)
    if map_btn is not None:
        rows.append([map_btn])
    rows.append([InlineKeyboardButton(text="🗑 Сбросить старт", callback_data="origin:clear")])
    await _safe_answer(
        message,
        f"📍 Точка «откуда» запомнена: {display_label}\n🕒 Зафиксировано сейчас. Теперь напишите, куда едете.",
        user_origins,
        known_users,
        storage=storage,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.edited_message(F.location)
async def on_live_location_update(message: Message, user_origins: dict, storage=None):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id) or user_id is None or message.location is None:
        return
    lat, lon = message.location.latitude, message.location.longitude
    user_origins[user_id] = (lat, lon)
    prev_label = (USER_ORIGIN_META.get(user_id) or {}).get("label") or f"{lat:.4f}, {lon:.4f}"
    USER_ORIGIN_META[user_id] = {"label": prev_label, "ts": time.time()}
    if storage is not None:
        await storage.set_user_origin(user_id, lat, lon)


@router.message(F.text == BTN_LOCATION)
async def on_location_button(
    message: Message,
    user_origins: dict,
    known_users: set,
    state: FSMContext | None = None,
    storage=None,
):
    # Кнопка теперь обычная текстовая (request_location часть клиентов
    # игнорирует): объясняем, как прислать геопозицию через вложения.
    # Сама геопозиция по-прежнему принимается обработчиком F.location ниже.
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    await _clear_support_mode(user_id, state)
    if state is not None:
        try:
            await state.set_state(OriginTextState.waiting_address)
        except Exception:
            pass
    await _safe_answer(
        message,
        "📍 Пришлите геопозицию: кнопка 📎 (скрепка) → «Геопозиция» → отправить, затем напишите, куда едете.\n"
        "Или просто напишите адрес, откуда едете (только его) — запомню точку и спрошу, куда.\n"
        "Можно и сразу обе точки одной строкой: «Преображенская 24 -> Аркадия».",
        user_origins,
        known_users,
        storage=storage,
        reply_markup=_keyboard_for_user(user_id),
    )
    # Запасной путь для клиентов, где вложения с геопозицией не работают:
    # внутри веб-приложения геопозиция берётся браузером по кнопке 🎯.
    map_markup = _interactive_map_markup(user_id)
    if map_markup is not None:
        await _safe_answer(
            message,
            "🗺 Если вложения в вашем клиенте не работают — откройте карту и нажмите там 🎯.",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=map_markup,
        )


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(
    message: Message,
    store,
    http,
    cache,
    user_origins: dict,
    known_users: set,
    state: FSMContext | None = None,
    storage=None,
    user_places: dict | None = None,
    user_radii: dict | None = None,
    last_route_requests: dict | None = None,
    active_route_watches: dict | None = None,
):
    user_id = message.from_user.id if message.from_user else None
    if not _is_access_allowed(user_id):
        return
    await _ensure_user_registered(message.from_user, message.bot, known_users, storage=storage)
    if await _try_handle_admin_reply(message, user_origins, known_users, storage=storage):
        return
    if await _is_in_support_mode(user_id, state):
        await _clear_support_mode(user_id, state)
        support_text = (message.text or "").strip()
        if config.ALLOWED_USER_ID and message.bot is not None:
            reply_kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="✉️ Ответить", callback_data=f"adm_reply:{user_id}")]]
            )
            sent_msg = await _notify_admin(
                message.bot,
                f"📩 Сообщение в поддержку от пользователя:\n{_format_user(message.from_user)}\n\n{support_text}",
                reply_markup=reply_kb,
            )
            if sent_msg is not None:
                admin_msg_id = getattr(sent_msg, "message_id", None)
                _remember_support_reply_target(admin_msg_id, user_id)
                if storage is not None and admin_msg_id is not None and user_id is not None:
                    await storage.save_support_target(admin_msg_id, user_id)
        await _safe_answer(
            message,
            "✅ Сообщение отправлено разработчику. Ожидайте ответ.",
            user_origins,
            known_users,
            storage=storage,
            reply_markup=_keyboard_for_user(user_id),
        )
        return

    saved_origin = user_origins.get(user_id) if user_id is not None else None
    if not await _safe_chat_action(message, "typing", user_origins, known_users, storage=storage):
        return
    status_msg = await _safe_answer(message, "⏳ Ищу адреса и строю маршрут...", user_origins, known_users, storage=storage)
    if status_msg is None and user_id not in known_users:
        return

    text = message.text.strip()
    parsed = parse_route_parts(text)
    awaiting_origin = await _is_awaiting_origin_address(state)
    if parsed is None and not saved_origin and not awaiting_origin:
        parsed = await extract_route_points(text, http=http, storage=storage)

    # Явный запрос смены старта действует и при уже сохранённой точке.
    if awaiting_origin:
        if parsed is not None:
            await _clear_support_mode(user_id, state)
        else:
            o, o_info = await _resolve(http, text, cache, storage=storage, user_id=user_id, user_places=user_places)
            if o:
                origin_label = o[2] if len(o) > 2 and o[2] else o_info
                if user_id is not None:
                    user_origins[user_id] = (o[0], o[1])
                    USER_ORIGIN_META[user_id] = {"label": origin_label, "ts": time.time()}
                    if storage is not None:
                        await storage.set_user_origin(user_id, o[0], o[1])
                await _clear_support_mode(user_id, state)
                await _safe_delete_status(status_msg)
                rows = []
                map_btn = _interactive_map_button(user_id)
                if map_btn is not None:
                    rows.append([map_btn])
                rows.append([InlineKeyboardButton(text="🗑 Сбросить старт", callback_data="origin:clear")])
                await _safe_answer(
                    message,
                    f"📍 Точка «откуда» запомнена: {origin_label}\nТеперь напишите, куда едете.",
                    user_origins,
                    known_users,
                    storage=storage,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                )
                return
            await _safe_delete_status(status_msg)
            await _safe_answer(
                message,
                f"Не нашёл адрес «{text}» ({o_info}).\n"
                "Пришлите геопозицию через 📎 или напишите другой адрес, откуда едете. "
                "Либо сразу обе точки: «откуда -> куда».",
                user_origins,
                known_users,
                storage=storage,
                reply_markup=_keyboard_for_user(user_id),
            )
            return

    if parsed is not None:
        o, o_info = await _resolve(http, parsed[0], cache, storage=storage, user_id=user_id, user_places=user_places)
        d, d_info = await _resolve(http, parsed[1], cache, storage=storage, user_id=user_id, user_places=user_places)
        if not o or not d:
            missing = []
            if not o:
                missing.append(f"откуда: {o_info}")
            if not d:
                missing.append(f"куда: {d_info}")
            err_msg = "Не нашёл:\n• " + "\n• ".join(missing)
            await _safe_delete_status(status_msg)
            await report_user_error_to_admin(message.bot, message.from_user, "Поиск адреса", err_msg, user_input=text)
            await _safe_answer(message, err_msg, user_origins, known_users, storage=storage)
            return
        origin, dest = (o[0], o[1]), (d[0], d[1])
        origin_label, dest_label = o_info, d_info
        used_saved_origin = False
    else:
        if not saved_origin:
            await _safe_delete_status(status_msg)
            if state is not None:
                try:
                    await state.set_state(OriginTextState.waiting_address)
                except Exception:
                    pass
            await _safe_answer(
                message,
                "Не хватает точки «откуда». Нажмите «📍 Моя геопозиция» и пришлите геопозицию "
                "или просто напишите адрес, откуда едете, — запомню и спрошу, куда. "
                "Или сразу две точки: «откуда -> куда».",
                user_origins,
                known_users,
                storage=storage,
                reply_markup=_keyboard_for_user(user_id),
            )
            return
        d, d_info = await _resolve(http, text, cache, storage=storage, user_id=user_id, user_places=user_places)
        if not d:
            err_msg = f"Не нашёл: {d_info}"
            await _safe_delete_status(status_msg)
            await report_user_error_to_admin(message.bot, message.from_user, "Поиск адреса", err_msg, user_input=text)
            await _safe_answer(message, err_msg, user_origins, known_users, storage=storage)
            return
        origin, dest = saved_origin, (d[0], d[1])
        _, origin_full = _origin_display_label(user_origins, user_id)
        origin_label, dest_label = origin_full or "Моя геопозиция", d_info
        used_saved_origin = True

    await _safe_edit_status(status_msg, f"⏳ Маршрут: {origin_label} → {dest_label}. Подбираю объезд...")
    if not await _safe_chat_action(message, "typing", user_origins, known_users, storage=storage):
        await _safe_delete_status(status_msg)
        return

    await _execute_and_send_route(
        message,
        user_id,
        origin,
        dest,
        origin_label,
        dest_label,
        store,
        http,
        user_origins,
        known_users,
        storage=storage,
        user_radii=user_radii,
        last_route_requests=last_route_requests,
        active_route_watches=active_route_watches,
        status_msg=status_msg,
        used_saved_origin=used_saved_origin,
    )
