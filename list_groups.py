"""Показывает id твоих групп — их вписываешь в GROUPS."""
from telethon.sessions import StringSession
from telethon.sync import TelegramClient

import config

with TelegramClient(StringSession(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH) as client:
    for d in client.iter_dialogs():
        if d.is_group or d.is_channel:
            print(f"{d.id}\t{d.name}")
