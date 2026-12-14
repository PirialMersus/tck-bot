# route-bot

Telegram-бот для навигации в объезд свежих отметок из городских чатов.

## Как это работает
1. Telethon слушает новые и отредактированные сообщения в группах из `GROUPS`, а также быстрые reply-ответы («уехали», «чисто», «подтверждаю»).
2. Gemini API (с локальным префильтром флуда, ретраями и fallback-моделью) извлекает места, типы угроз и время.
3. Каскад геокодеров (Pelias / Photon / ArcGIS / Nominatim) с учётом переименованных улиц Одессы, LRU и SQLite-кэшем переводит адрес в координаты.
4. По запросу пользователя бот строит маршрут (OSRM + avoid-полигоны OpenRouteService + обходные точки), рисует схему в отдельном потоке, открывает интерактивный WebApp с проверкой подписи Telegram и выдаёт ссылки для Google Maps, Waze и Apple Maps.

Тексты сообщений из групп не сохраняются. В локальном SQLite (`DB_PATH`) хранятся только обезличенные координаты отметок, кэш геокодера и настройки пользователей (дом, работа, радиус, последняя геопозиция).
Для закрытия бота только на одного владельца задайте `RESTRICT_TO_ALLOWED_USER=1` (тогда бот и WebApp отвечают исключительно `ALLOWED_USER_ID`).

## Запуск на Mac (проверка)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python selftest.py          # офлайн-проверка логики и интеграции
cp .env.example .env        # заполни ключи (ниже)
python make_session.py      # войти в Telegram, получить TG_SESSION
python list_groups.py       # узнать id групп -> GROUPS
python main.py
```

## Основные команды бота
- `/start`, `/help` — инструкция и главное меню
- `/events` — список активных отметок, карта-картинка и кнопка интерактивной карты
- `/home [адрес]`, `/work [адрес]` — сохранить Дом / Работу или построить маршрут туда
- `/repeat` — перестроить последний маршрут по свежим отметкам
- `/alerts` — вкл/выкл фоновых уведомлений о новых отметках на недавнем маршруте
- `/support`, `/cancel` — написать разработчику / отменить действие
- `/status`, `/add`, `/remove` — админские команды для `ALLOWED_USER_ID`

## Ключи
- `TG_API_ID`, `TG_API_HASH`: https://my.telegram.org → API development tools.
- `BOT_TOKEN`: @BotFather → /newbot.
- `ALLOWED_USER_ID`: твой числовой id (@userinfobot).
- `GEMINI_API_KEY`: https://aistudio.google.com/apikey.
- `ORS_API_KEY`: https://openrouteservice.org → бесплатный токен (маршруты с `avoid_polygons` и геокодер Pelias).

## Render
1. Залей папку в **приватный** репозиторий GitHub (`.env` и `data/` в `.gitignore`).
2. Render → New → Blueprint → выбери репозиторий (подхватит `render.yaml`) и впиши значения переменных.
3. На бесплатном плане Web Service (`plan: free`) Render усыпляет сервис без входящих HTTP-запросов, а локальный диск не сохраняется между деплоями. Для стабильной 24/7 работы используйте платный сервис с постоянным диском или внешний keep-alive пинг на `/health`.
