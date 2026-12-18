import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("pnl_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
BOT_HANDLE = os.getenv("BOT_HANDLE", "@pnl_calendar_bot").strip()
DB_PATH = os.getenv("DB_PATH", "pnl_bot.db").strip()
DEV_MODE = os.getenv("DEV_MODE", "0").strip() == "1"

MSK_TZ = ZoneInfo("Europe/Moscow")
BASE_DIR = Path(__file__).resolve().parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"


# =========================
# Database Layer (SQLite)
# =========================
async def init_db() -> None:
    db_parent = Path(DB_PATH).parent
    if str(db_parent) not in ("", "."):
        db_parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                initial_deposit REAL DEFAULT 0,
                currency TEXT DEFAULT '$',
                theme TEXT DEFAULT 'dark',
                notify_enabled INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS days (
                user_id INTEGER NOT NULL,
                date_key TEXT NOT NULL,
                pnl REAL,
                sign TEXT NOT NULL DEFAULT '0',
                note TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, date_key),
                FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
            )
            """
        )
        await db.commit()


async def ensure_user(user_id: int, username: str = "", first_name: str = "") -> Dict[str, Any]:
    now_iso = datetime.now(MSK_TZ).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE users.username END,
                first_name = CASE WHEN excluded.first_name != '' THEN excluded.first_name ELSE users.first_name END
            """,
            (user_id, username or "", first_name or "", now_iso),
        )
        await db.commit()
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row)


async def get_user_state(user_id: int) -> Dict[str, Any]:
    user = await ensure_user(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT date_key, pnl, sign, note FROM days WHERE user_id = ? ORDER BY date_key ASC",
            (user_id,),
        ) as cur:
            rows = await cur.fetchall()

    days: Dict[str, Dict[str, Any]] = {}
    total_pnl = 0.0
    for r in rows:
        pnl_val = r["pnl"]
        if pnl_val is not None:
            total_pnl += float(pnl_val)
        days[r["date_key"]] = {
            "pnl": pnl_val,
            "sign": r["sign"],
            "note": r["note"] or "",
        }

    initial_deposit = float(user["initial_deposit"] or 0.0)
    current_balance = round(initial_deposit + total_pnl, 2)

    return {
        "user_id": user_id,
        "initial_deposit": initial_deposit,
        "currency": user["currency"] or "$",
        "theme": user["theme"] or "dark",
        "notify_enabled": bool(user["notify_enabled"]),
        "bot_handle": BOT_HANDLE,
        "total_pnl": round(total_pnl, 2),
        "current_balance": current_balance,
        "days": days,
    }


async def upsert_day(
    user_id: int,
    date_key: str,
    pnl: Optional[float],
    sign: str,
    note: str = "",
) -> None:
    await ensure_user(user_id)
    now_iso = datetime.now(MSK_TZ).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO days (user_id, date_key, pnl, sign, note, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, date_key) DO UPDATE SET
                pnl = excluded.pnl,
                sign = excluded.sign,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (user_id, date_key, pnl, sign, note.strip(), now_iso),
        )
        await db.commit()


async def delete_day(user_id: int, date_key: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM days WHERE user_id = ? AND date_key = ?",
            (user_id, date_key),
        )
        await db.commit()


async def update_user_settings(
    user_id: int,
    initial_deposit: Optional[float] = None,
    currency: Optional[str] = None,
    theme: Optional[str] = None,
    notify_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    await ensure_user(user_id)
    updates = []
    params = []

    if initial_deposit is not None:
        updates.append("initial_deposit = ?")
        params.append(round(float(initial_deposit), 2))
    if currency is not None and currency in ("$", "€", "₽", "USDT"):
        updates.append("currency = ?")
        params.append(currency)
    if theme is not None and theme in ("dark", "light"):
        updates.append("theme = ?")
        params.append(theme)
    if notify_enabled is not None:
        updates.append("notify_enabled = ?")
        params.append(1 if notify_enabled else 0)

    if updates:
        params.append(user_id)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?",
                params,
            )
            await db.commit()

    return await get_user_state(user_id)


async def get_balance_before_date(user_id: int, date_key: str) -> float:
    state = await get_user_state(user_id)
    bal = float(state["initial_deposit"])
    for d_key, item in state["days"].items():
        if d_key < date_key and item["pnl"] is not None:
            bal += float(item["pnl"])
    return round(bal, 2)


# =========================
# Helpers
# =========================
def today_msk_key() -> str:
    return datetime.now(MSK_TZ).strftime("%Y-%m-%d")


def fmt_money(value: float, currency: str = "$", signed: bool = False) -> str:
    sign = ""
    if signed:
        if value > 0:
            sign = "+"
        elif value < 0:
            sign = "−"
    elif value < 0:
        sign = "−"

    abs_val = abs(value)
    if abs(abs_val - round(abs_val)) < 1e-6:
        num_str = f"{int(round(abs_val)):,}".replace(",", " ")
    else:
        num_str = f"{abs_val:,.2f}".replace(",", " ")

    if currency == "USDT":
        return f"{sign}{num_str} USDT"
    return f"{sign}{num_str} {currency}"


def build_webapp_keyboard(include_no_trade: bool = False) -> Optional[InlineKeyboardMarkup]:
    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append(
            [
                InlineKeyboardButton(
                    text="📊 Открыть PnL Календарь",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            ]
        )
    if include_no_trade:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏸ Не торговал сегодня",
                    callback_data="no_trade_today",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def verify_telegram_init_data(init_data: str) -> Dict[str, Any]:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing Telegram initData")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Invalid Telegram initData: missing hash")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Telegram signature verification failed")

    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Missing user payload")

    try:
        user_obj = json.loads(user_raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=401, detail="Corrupted user payload")

    return user_obj


async def get_current_tg_user(
    x_telegram_init_data: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    if x_telegram_init_data:
        user_obj = verify_telegram_init_data(x_telegram_init_data)
        await ensure_user(
            user_id=int(user_obj["id"]),
            username=user_obj.get("username", ""),
            first_name=user_obj.get("first_name", ""),
        )
        return user_obj

    if DEV_MODE:
        await ensure_user(user_id=1, username="dev", first_name="Developer")
        return {"id": 1, "username": "dev", "first_name": "Developer"}

    raise HTTPException(status_code=401, detail="Open inside Telegram Mini App")


# =========================
# Telegram Bot (aiogram 3)
# =========================
router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    state = await ensure_user(user.id, user.username or "", user.first_name or "")
    full_state = await get_user_state(user.id)
    cur = full_state["currency"]
    dep = full_state["initial_deposit"]

    if dep == 0 and not full_state["days"]:
        intro = (
            f"Привет, <b>{user.first_name}</b>! 👋\n\n"
            "Я твой <b>PnL Календарь и трекер баланса</b>.\n\n"
            "🔹 <b>Шаг 1:</b> просто отправь мне свой текущий стартовый баланс цифрой (например, <code>500</code>) "
            "или задай его прямо внутри приложения.\n"
            "🔹 <b>Шаг 2:</b> каждый вечер в <b>20:00 МСК</b> я буду спрашивать твой актуальный баланс — "
            "ты кидаешь одно число, а я сам считаю дневной PnL и обновляю календарь с графиком.\n\n"
            "💡 Также в любой момент можно писать сразу дневной результат со знаком: <code>+45</code> или <code>-20</code> "
            "(можно добавить заметку: <code>+45 отличный вход по EUR/USD</code>)."
        )
    else:
        intro = (
            f"С возвращением, <b>{user.first_name}</b>! 📈\n\n"
            f"💰 Текущий баланс: <b>{fmt_money(full_state['current_balance'], cur)}</b>\n"
            f"📊 Общий PnL: <b>{fmt_money(full_state['total_pnl'], cur, signed=True)}</b>\n"
            f"🔔 Напоминание в 20:00 МСК: <b>{'включено' if full_state['notify_enabled'] else 'выключено'}</b>\n\n"
            "Отправь новый баланс числом (например, <code>1240</code>) или итог дня со знаком (<code>+35</code> / <code>-15</code>)."
        )

    await message.answer(intro, reply_markup=build_webapp_keyboard())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    text = (
        "<b>Как пользоваться ботом:</b>\n\n"
        "• <code>1240</code> — записать <b>текущий баланс</b> (бот сам вычтет прошлый баланс и посчитает PnL за сегодня).\n"
        "• <code>+45</code> или <code>-20</code> — записать <b>дневной PnL</b> напрямую.\n"
        "• <code>1240 пробой уровня</code> — записать баланс/PnL + заметку к дню.\n\n"
        "<b>Команды:</b>\n"
        "/deposit <code>1000</code> — установить стартовый депозит\n"
        "/stats — краткая сводка по счёту\n"
        "/notify — включить или выключить напоминание в 20:00 МСК\n"
        "/start — открыть главное меню и календарь"
    )
    await message.answer(text, reply_markup=build_webapp_keyboard())


@router.message(Command("deposit"))
async def cmd_deposit(message: Message) -> None:
    if not message.from_user or not message.text:
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Укажи сумму после команды, например: <code>/deposit 1000</code>")
        return

    raw_num = parts[1].strip().replace(",", ".").replace(" ", "")
    try:
        val = float(raw_num)
        if val < 0:
            raise ValueError
    except ValueError:
        await message.answer("Не понял сумму. Пример: <code>/deposit 1000</code>")
        return

    state = await update_user_settings(message.from_user.id, initial_deposit=val)
    cur = state["currency"]
    await message.answer(
        f"✅ Стартовый депозит обновлён: <b>{fmt_money(state['initial_deposit'], cur)}</b>\n"
        f"💰 Текущий баланс с учётом истории: <b>{fmt_money(state['current_balance'], cur)}</b>",
        reply_markup=build_webapp_keyboard(),
    )


@router.message(Command("notify"))
async def cmd_notify(message: Message) -> None:
    if not message.from_user:
        return
    state = await get_user_state(message.from_user.id)
    new_val = not state["notify_enabled"]
    await update_user_settings(message.from_user.id, notify_enabled=new_val)
    status_txt = "включено 🔔 (каждый день в 20:00 МСК)" if new_val else "выключено 🔕"
    await message.answer(f"Ежедневное напоминание теперь <b>{status_txt}</b>.")


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    if not message.from_user:
        return
    state = await get_user_state(message.from_user.id)
    cur = state["currency"]
    days = state["days"]

    wins = sum(1 for d in days.values() if d["sign"] == "+")
    losses = sum(1 for d in days.values() if d["sign"] == "-")
    total_days = wins + losses
    winrate = (wins / total_days * 100) if total_days else 0.0

    month_prefix = today_msk_key()[:7]
    month_pnl = sum(
        float(d["pnl"])
        for k, d in days.items()
        if k.startswith(month_prefix) and d["pnl"] is not None
    )

    roi_line = ""
    if state["initial_deposit"] > 0:
        roi = (state["total_pnl"] / state["initial_deposit"]) * 100
        roi_line = f"📈 Доходность (ROI): <b>{roi:+.2f}%</b>\n"

    text = (
        "<b>📊 Сводка по счёту</b>\n\n"
        f"💰 Текущий баланс: <b>{fmt_money(state['current_balance'], cur)}</b>\n"
        f"🏦 Стартовый депозит: <b>{fmt_money(state['initial_deposit'], cur)}</b>\n"
        f"💵 Общий PnL: <b>{fmt_money(state['total_pnl'], cur, signed=True)}</b>\n"
        f"{roi_line}"
        f"📅 PnL за этот месяц: <b>{fmt_money(month_pnl, cur, signed=True)}</b>\n"
        f"🎯 Винрейт: <b>{winrate:.1f}%</b> ({wins}🟢 / {losses}🔴)"
    )
    await message.answer(text, reply_markup=build_webapp_keyboard())


@router.callback_query(F.data == "no_trade_today")
async def cb_no_trade(callback: CallbackQuery) -> None:
    await callback.answer("Принято! Хорошего отдыха 👍")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=build_webapp_keyboard(include_no_trade=False))


NUMBER_PATTERN = re.compile(r"^\s*([+\-−]?)\s*(\d+(?:[.,]\d+)?)\s*(.*)$", re.DOTALL)


@router.message(F.text)
async def handle_balance_or_pnl(message: Message) -> None:
    if not message.from_user or not message.text:
        return
    text = message.text.strip()
    if text.startswith("/"):
        return

    match = NUMBER_PATTERN.match(text)
    if not match:
        await message.answer(
            "Отправь просто число — например:\n"
            "• <code>1240</code> (твой новый баланс — я сам посчитаю PnL)\n"
            "• <code>+45</code> или <code>-20</code> (прямой PnL за сегодня)",
            reply_markup=build_webapp_keyboard(),
        )
        return

    raw_sign, raw_num, note = match.group(1), match.group(2), match.group(3).strip()
    value = round(float(raw_num.replace(",", ".")), 2)
    user_id = message.from_user.id
    state = await get_user_state(user_id)
    cur = state["currency"]
    today_key = today_msk_key()

    # Case 1: Explicit + or - sign -> record direct daily PnL
    if raw_sign in ("+", "-", "−"):
        daily_pnl = value if raw_sign == "+" else -value
        sign = "+" if daily_pnl > 0 else ("-" if daily_pnl < 0 else "0")
        await upsert_day(user_id, today_key, daily_pnl, sign, note)
        updated = await get_user_state(user_id)
        emoji = "🟢" if daily_pnl > 0 else ("🔴" if daily_pnl < 0 else "⚪️")
        note_str = f"\n📝 Заметка: <i>{note}</i>" if note else ""
        await message.answer(
            f"{emoji} <b>Записано за {today_key}!</b>\n\n"
            f"Дневной PnL: <b>{fmt_money(daily_pnl, cur, signed=True)}</b>\n"
            f"Текущий баланс: <b>{fmt_money(updated['current_balance'], cur)}</b>"
            f"{note_str}",
            reply_markup=build_webapp_keyboard(),
        )
        return

    # Case 2: Plain number -> initial deposit (if fresh account) OR current balance
    if state["initial_deposit"] == 0 and not state["days"]:
        updated = await update_user_settings(user_id, initial_deposit=value)
        await message.answer(
            f"✅ <b>Стартовый баланс установлен: {fmt_money(updated['initial_deposit'], cur)}</b>\n\n"
            "Теперь каждый вечер в <b>20:00 МСК</b> я пришлю напоминание. "
            "Просто отправь новый баланс числом — я сам посчитаю разницу и обновлю календарь!",
            reply_markup=build_webapp_keyboard(),
        )
        return

    prev_balance = await get_balance_before_date(user_id, today_key)
    daily_pnl = round(value - prev_balance, 2)
    sign = "+" if daily_pnl > 0 else ("-" if daily_pnl < 0 else "0")
    await upsert_day(user_id, today_key, daily_pnl, sign, note)
    updated = await get_user_state(user_id)

    emoji = "🟢" if daily_pnl > 0 else ("🔴" if daily_pnl < 0 else "⚪️")
    pct_str = ""
    if prev_balance > 0:
        pct = (daily_pnl / prev_balance) * 100
        pct_str = f" ({pct:+.2f}%)"
    note_str = f"\n📝 Заметка: <i>{note}</i>" if note else ""

    await message.answer(
        f"{emoji} <b>Баланс обновлён ({today_key})</b>\n\n"
        f"Было: {fmt_money(prev_balance, cur)}\n"
        f"Стало: <b>{fmt_money(value, cur)}</b>\n"
        f"Итог дня: <b>{fmt_money(daily_pnl, cur, signed=True)}</b>{pct_str}"
        f"{note_str}\n\n"
        "Календарь и график в приложении уже обновлены!",
        reply_markup=build_webapp_keyboard(),
    )


# =========================
# Daily 20:00 MSK Scheduler
# =========================
async def send_daily_checkin(bot: Bot) -> None:
    today_key = today_msk_key()
    logger.info("Running daily 20:00 MSK check-in for %s", today_key)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT user_id, currency FROM users WHERE notify_enabled = 1"
        ) as cur:
            users = await cur.fetchall()

    for row in users:
        uid = int(row["user_id"])
        try:
            state = await get_user_state(uid)
            # Skip if already recorded today
            if today_key in state["days"]:
                continue

            cur_sym = state["currency"]
            bal_str = fmt_money(state["current_balance"], cur_sym)
            msg = (
                "🕗 <b>20:00 МСК — время подвести итоги дня!</b>\n\n"
                f"Прошлый баланс: <b>{bal_str}</b>\n"
                "Отправь в ответ свой <b>текущий баланс</b> (например, <code>1240</code>) "
                "или результат со знаком (<code>+35</code> / <code>-15</code>) — "
                "я сам посчитаю PnL и обновлю календарь."
            )
            await bot.send_message(
                uid,
                msg,
                reply_markup=build_webapp_keyboard(include_no_trade=True),
            )
            await asyncio.sleep(0.05)  # Respect Telegram rate limits
        except Exception as exc:
            logger.warning("Failed to send check-in to user %s: %s", uid, exc)


# =========================
# FastAPI Lifespan & Routes
# =========================
bot_instance: Optional[Bot] = None
dp_instance: Optional[Dispatcher] = None
polling_task: Optional[asyncio.Task] = None
scheduler = AsyncIOScheduler(timezone=MSK_TZ)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_instance, dp_instance, polling_task
    await init_db()

    if BOT_TOKEN:
        bot_instance = Bot(
            token=BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        dp_instance = Dispatcher()
        dp_instance.include_router(router)

        if WEBAPP_URL.startswith("https://"):
            try:
                await bot_instance.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="PnL Календарь",
                        web_app=WebAppInfo(url=WEBAPP_URL),
                    )
                )
            except Exception as exc:
                logger.warning("Could not set menu button automatically: %s", exc)

        scheduler.add_job(
            send_daily_checkin,
            trigger=CronTrigger(hour=20, minute=0, timezone=MSK_TZ),
            args=[bot_instance],
            id="daily_20_msk_checkin",
            replace_existing=True,
        )
        scheduler.start()
        polling_task = asyncio.create_task(
            dp_instance.start_polling(bot_instance, handle_signals=False)
        )
        logger.info("Telegram bot & 20:00 MSK scheduler started.")
    else:
        logger.warning("BOT_TOKEN is not set! Running Web API only.")

    yield

    if scheduler.running:
        scheduler.shutdown(wait=False)
    if polling_task:
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass
    if bot_instance:
        await bot_instance.session.close()


app = FastAPI(title="PnL Calendar Telegram Bot & Mini App", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class DayPayload(BaseModel):
    date_key: str
    pnl: Optional[float] = None
    sign: str = "0"
    note: str = ""
    delete: bool = False


class SettingsPayload(BaseModel):
    initial_deposit: Optional[float] = None
    currency: Optional[str] = None
    theme: Optional[str] = None
    notify_enabled: Optional[bool] = None


class ImportPayload(BaseModel):
    initial_deposit: Optional[float] = None
    currency: Optional[str] = None
    days: Dict[str, Dict[str, Any]] = {}


@app.get("/health")
async def health():
    return {"status": "ok", "time_msk": datetime.now(MSK_TZ).isoformat()}


@app.get("/", response_class=HTMLResponse)
async def serve_mini_app():
    if STATIC_INDEX.exists():
        return FileResponse(STATIC_INDEX)
    return HTMLResponse("<h1>index.html not found</h1>", status_code=404)


@app.get("/api/state")
async def api_get_state(tg_user: Dict[str, Any] = Depends(get_current_tg_user)):
    return await get_user_state(int(tg_user["id"]))


@app.post("/api/day")
async def api_save_day(
    payload: DayPayload,
    tg_user: Dict[str, Any] = Depends(get_current_tg_user),
):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", payload.date_key):
        raise HTTPException(status_code=400, detail="Invalid date_key format (expected YYYY-MM-DD)")

    user_id = int(tg_user["id"])
    if payload.delete or (payload.pnl is None and payload.sign == "0" and not payload.note.strip()):
        await delete_day(user_id, payload.date_key)
    else:
        sign = payload.sign
        if payload.pnl is not None:
            sign = "+" if payload.pnl > 0 else ("-" if payload.pnl < 0 else "0")
        elif sign not in ("+", "-", "0"):
            sign = "0"
        await upsert_day(user_id, payload.date_key, payload.pnl, sign, payload.note)

    return await get_user_state(user_id)


@app.post("/api/settings")
async def api_save_settings(
    payload: SettingsPayload,
    tg_user: Dict[str, Any] = Depends(get_current_tg_user),
):
    return await update_user_settings(
        user_id=int(tg_user["id"]),
        initial_deposit=payload.initial_deposit,
        currency=payload.currency,
        theme=payload.theme,
        notify_enabled=payload.notify_enabled,
    )


@app.post("/api/import")
async def api_import_data(
    payload: ImportPayload,
    tg_user: Dict[str, Any] = Depends(get_current_tg_user),
):
    user_id = int(tg_user["id"])
    if payload.initial_deposit is not None or payload.currency is not None:
        await update_user_settings(
            user_id=user_id,
            initial_deposit=payload.initial_deposit,
            currency=payload.currency,
        )

    for date_key, item in payload.days.items():
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_key):
            continue
        pnl = item.get("pnl")
        if pnl is not None:
            try:
                pnl = round(float(pnl), 2)
            except (TypeError, ValueError):
                pnl = None
        sign = item.get("sign")
        if pnl is not None:
            sign = "+" if pnl > 0 else ("-" if pnl < 0 else "0")
        elif sign not in ("+", "-", "0"):
            sign = "0"
        note = str(item.get("note", "") or "")
        await upsert_day(user_id, date_key, pnl, sign, note)

    return await get_user_state(user_id)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("bot_server:app", host="0.0.0.0", port=port, reload=False)
