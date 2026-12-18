# PnL Calendar Telegram Bot + Mini App

Готовый сервер в одном Python-процессе:
- **Telegram-бот (`aiogram 3`)**: принимает текущий баланс одной цифрой (или PnL со знаком `+45` / `-20`), автоматически вычисляет дневную разницу и обновляет базу.
- **Авто-напоминание в 20:00 МСК (`APScheduler`)**: каждый вечер напоминает пользователям ввести баланс (пропускает тех, кто уже отметил день).
- **Telegram Mini App (`FastAPI` + `static/index.html`)**: календарь, график динамики роста, тёмная/светлая тема, начальный депозит, карточка «Поделиться» и полная синхронизация с ботом через защищённый API (`initData` HMAC-SHA256).
- **База данных (`SQLite`)**: изолированное хранение для каждого пользователя Telegram.

## Быстрый запуск на Railway / Render / Amvera / Timeweb / VPS

1. Создайте бота в `@BotFather` (`/newbot`) и скопируйте `BOT_TOKEN`.
2. Загрузите файлы этого архива в свой репозиторий GitHub (или напрямую на хостинг).
3. Подключите репозиторий на **Railway.app**, **Render.com** или **Amvera** (проект подхватится автоматически через `Dockerfile` или `Procfile`).
4. Добавьте переменные окружения (Environment Variables):
   - `BOT_TOKEN` — токен от `@BotFather`
   - `WEBAPP_URL` — выданная хостингом HTTPS-ссылка (например, `https://pnl-bot.up.railway.app`)
   - `BOT_HANDLE` — `@имя_вашего_бота`
   - `DB_PATH` — путь к файлу базы (если подключён постоянный диск/Volume, например `/data/pnl_bot.db`)
5. В `@BotFather` → `/mybots` → ваш бот → **Bot Settings → Menu Button** (или **Configure Mini App**) укажите ту же ссылку `WEBAPP_URL`.
