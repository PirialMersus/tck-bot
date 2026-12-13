import asyncio
import logging
import os

import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from telethon import TelegramClient, events
from telethon.sessions import StringSession

import bot as bot_module
import config
from extract import extract
from geo import geocode
from store import Event, Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("main")


async def start_health_server():
    app = web.Application()
    async def ok(_request):
        return web.Response(text="ok")
    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    if not config.GROUPS:
        raise SystemExit("В GROUPS нет ни одной группы. Запусти list_groups.py и впиши id.")
    if not config.ALLOWED_USER_ID:
        raise SystemExit("Укажи ALLOWED_USER_ID: бот отвечает только владельцу.")

    http = httpx.AsyncClient()
    store = Store(config.TTL_MINUTES)
    cache: dict = {}
    sem = asyncio.Semaphore(3)

    tg = TelegramClient(StringSession(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    await tg.connect()
    if not await tg.is_user_authorized():
        raise SystemExit("Сессия Telegram недействительна. Создай новую: python make_session.py")
    await tg.get_dialogs()  # прогреваем кэш, чтобы Telethon узнал группы по id

    async def on_message(ev):
        text = (ev.raw_text or "").strip()
        if len(text) < 4:
            return
        async with sem:
            items = await extract(text)
        base_ts = ev.message.date.timestamp()
        for it in items:
            pos = await geocode(http, it["place_normalized"], cache) or await geocode(http, it["place"], cache)
            if not pos:
                log.info("место не найдено")
                continue
            lat, lon, _ = pos
            if it["status"] == "cleared":
                log.info("снято отметок: %d", store.remove_near(lat, lon, 300))
                continue
            added = store.add(Event(base_ts - it["minutes_ago"] * 60, lat, lon, it["place_normalized"], it["kind"]))
            log.info("отметка %s", "добавлена" if added else "обновлена/пропущена")

    tg.add_event_handler(on_message, events.NewMessage(chats=config.GROUPS, incoming=True))

    bot = Bot(config.BOT_TOKEN)
    await bot.set_my_commands([
        BotCommand(command="start", description="Справка и как пользоваться"),
        BotCommand(command="events", description="Активные отметки"),
        BotCommand(command="help", description="Помощь"),
    ])
    dp = Dispatcher(store=store, http=http, cache=cache, state={"origin": None})
    dp.include_router(bot_module.router)

    await start_health_server()
    log.info("запущено: слежу за %d групп(ами)", len(config.GROUPS))
    await asyncio.gather(tg.run_until_disconnected(), dp.start_polling(bot))


if __name__ == "__main__":
    asyncio.run(main())
