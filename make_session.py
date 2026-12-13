"""Запусти ОДИН РАЗ на своём Mac: войдёшь в Telegram и получишь строку сессии для TG_SESSION."""
from telethon.sessions import StringSession
from telethon.sync import TelegramClient

api_id = int(input("TG_API_ID: ").strip())
api_hash = input("TG_API_HASH: ").strip()

with TelegramClient(StringSession(), api_id, api_hash) as client:  # спросит телефон, код и пароль 2FA
    print("\nВот строка сессии. Она равна полному доступу к аккаунту: храни в секрете.\n")
    print(client.session.save())
