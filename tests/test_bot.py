from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.methods import SendMessage

import bot
import config
from storage import SQLiteStorage
from store import Store


@pytest.mark.asyncio
async def test_bot_callback_handlers(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(bot, "_execute_and_send_route", send)
    monkeypatch.setattr(bot, "_safe_answer", AsyncMock())
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=2), message=object(), data="route:reverse", answer=AsyncMock()
    )
    route = dict(origin=(1, 2), dest=(3, 4), origin_label="A", dest_label="B")
    await bot.on_route_action_callback(callback, Store(60), None, {}, set(), last_route_requests={2: route})
    assert send.await_args.args[2:6] == ((3, 4), (1, 2), "B", "A")


@pytest.fixture
def actor(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USER_ID", 17)
    monkeypatch.setattr(config, "RESTRICT_TO_ALLOWED_USER", False)
    for name in ("USER_ORIGIN_META", "USER_LABELS", "SUPPORT_REPLY_TARGETS", "ADMIN_ACTIVE_REPLY_TARGET"):
        monkeypatch.setattr(bot, name, {})
    monkeypatch.setattr(bot, "WAITING_SUPPORT_USERS", set())
    monkeypatch.setattr(bot, "_NOTIFIED_NEW_USERS", set())
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=17, full_name="User", username="u")
    msg.chat = SimpleNamespace(id=17)
    msg.text = "reply"
    msg.reply_to_message = None
    return msg


@pytest.mark.asyncio
async def test_reset_origin_persists(actor):
    db = SQLiteStorage(":memory:")
    origins = {}
    actor.location = SimpleNamespace(latitude=2, longitude=3)
    await bot.on_live_location_update(actor, origins, db)
    assert origins[17] == (2, 3)
    await bot.on_origin_clear_callback(actor, origins, db)
    assert not origins and not bot.USER_ORIGIN_META
    (row,) = await db.load_users()
    assert row["origin_lat"] is None and row["origin_lon"] is None
    await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("forbidden", [False, True])
async def test_delivery_errors(actor, forbidden, monkeypatch):
    exc = (TelegramForbiddenError if forbidden else TelegramAPIError)(
        method=SendMessage(chat_id=17, text="x"), message="delivery failed"
    )
    report = AsyncMock()
    monkeypatch.setattr(bot, "report_user_error_to_admin", report)
    origins = {17: (1, 2)}
    known = {17}
    for method in (
        actor.answer,
        actor.answer_photo,
        actor.bot.send_chat_action,
        actor.edit_text,
        actor.delete,
    ):
        method.side_effect = exc
    assert not await bot._safe_answer(actor, "x", origins, known)
    assert not await bot._safe_answer_photo(actor, b"x", "x", origins, known)
    assert await bot._safe_chat_action(actor, "typing", origins, known) is not forbidden
    await bot._safe_edit_status(actor, "x")
    await bot._safe_delete_status(actor)
    assert (17 in known) == (not forbidden)
    assert report.await_count == (0 if forbidden else 3)
    actor.answer.side_effect = None
    actor.bot.send_message.side_effect = exc
    bot.ADMIN_ACTIVE_REPLY_TARGET[17] = 42
    known.add(42)
    assert await bot._try_handle_admin_reply(actor, origins, known)
    assert (42 in known) == (not forbidden)


@pytest.mark.asyncio
async def test_support_flow(actor):
    await bot.on_support_start_callback(actor, {}, {17})
    assert 17 in bot.WAITING_SUPPORT_USERS
    await bot.on_cancel(actor, {}, {17})
    assert not bot.WAITING_SUPPORT_USERS
    for target in ["bad", "42", "cancel"]:
        actor.data = "adm_reply:" + target
        await bot.on_admin_reply_callback(actor)
    assert not bot.ADMIN_ACTIVE_REPLY_TARGET
    reply = SimpleNamespace(message_id=7, text="📩 Сообщение в поддержку от пользователя: (id: 42)")
    assert await bot._extract_support_target(reply) == 42
    bot._remember_support_reply_target(7, 43)
    assert await bot._extract_support_target(reply) == 43
    storage = AsyncMock()
    storage.get_support_target.return_value = 44
    reply.message_id = 8
    reply.text = ""
    assert await bot._extract_support_target(reply, storage) == 44
    assert not await bot._try_handle_admin_reply(actor, {}, set())
    actor.from_user.id = 99
    await bot.on_admin_reply_callback(actor)
    assert actor.answer.await_args.kwargs["show_alert"]


@pytest.mark.asyncio
async def test_places_and_repeat(actor, monkeypatch):
    resolve = AsyncMock(side_effect=[(None, "unknown"), ((1, 2, "place"), "")])
    send = AsyncMock()
    monkeypatch.setattr(bot, "_resolve", resolve)
    monkeypatch.setattr(bot, "_execute_and_send_route", send)
    origins = {}
    places = {}
    args = (actor, Store(60), None, {}, origins, {17})
    db = SQLiteStorage(":memory:")
    for text in ["/home", "/home unknown", "/home place", "/home"]:
        actor.text = text
        await bot.on_home_command(*args, storage=db, user_places=places)
    assert places[17]["home"] == (1, 2, "place")
    assert (await db.load_users())[0]["home_label"] == "place"
    send.assert_not_awaited()
    origins[17] = (3, 4)
    await bot.on_home_command(*args, user_places=places)
    assert send.await_args.args[2:4] == ((3, 4), (1, 2))
    await bot.on_repeat_route(actor, args[1], None, origins, {17})
    last = {17: dict(origin=(1, 2), dest=(3, 4), origin_label="a", dest_label="b")}
    await bot.on_repeat_route(actor, args[1], None, origins, {17}, last_route_requests=last)
    assert send.await_count == 2
    assert send.await_args.args[2:4] == ((1, 2), (3, 4))
    await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("photo", [None, b"jpg"])
async def test_rejected_delivery_keeps_previous_route(monkeypatch, actor, photo):
    import routing

    route = routing.Route(500, 60, [[2, 1], [4, 3]])
    monkeypatch.setattr(bot, "build_route", AsyncMock(return_value=routing.Result(route, route, [], [], False)))
    monkeypatch.setattr(bot, "render_route_map", AsyncMock(return_value=photo))
    monkeypatch.setattr(bot, "report_user_error_to_admin", AsyncMock())
    error = TelegramAPIError(method=SendMessage(chat_id=17, text="x"), message="rejected")
    actor.bot.send_photo.side_effect = actor.bot.send_message.side_effect = error
    requests = {17: {"origin": (5, 6)}}
    watches = {}
    ok, reason = await bot.build_and_send_route_for_user(
        actor.bot, actor.from_user, (1, 2), (3, 4), "A", "B", Store(60), None, {}, {17},
        last_route_requests=requests, active_route_watches=watches,
    )
    assert not ok and "Telegram" in reason
    assert requests == {17: {"origin": (5, 6)}} and not watches
