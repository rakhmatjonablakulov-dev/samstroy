import asyncio
import html
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

# --- НАСТРОЙКИ (задаются в Environment Variables на Render) ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СВОЙ_ТОКЕН_БОТА")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://user:pass@host:5432/dbname")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://samstroy.onrender.com")
SUPER_ADMIN_ID = int(os.getenv("SUPER_ADMIN_ID", "123456789"))

# Оплата от прорабов супер-админу (Telegram Stars = "XTR", provider_token = "")
PAYMENT_PROVIDER_TOKEN = os.getenv("PAYMENT_PROVIDER_TOKEN", "")
CURRENCY = os.getenv("CURRENCY", "XTR")
FREE_TRIAL_DAYS = 7

TARIFFS = {
    "sub_30": {"title": "Доступ к боту — 30 дней", "days": 30, "amount": 100},
    "sub_90": {"title": "Доступ к боту — 90 дней", "days": 90, "amount": 270},
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("samstroy")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "index.html"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db_pool: Optional[asyncpg.Pool] = None


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_paid_active(paid_until: Optional[datetime]) -> bool:
    if not paid_until:
        return False
    return paid_until > now_utc()


def format_paid_status(paid_until: Optional[datetime]) -> str:
    if not paid_until:
        return "🔴 Не оплачено"
    current = now_utc()
    if paid_until > current:
        days_left = max(0, (paid_until - current).days)
        return f"🟢 Оплачено до {paid_until.strftime('%d.%m.%Y')} (~{days_left} дн.)"
    return f"🔴 Просрочено с {paid_until.strftime('%d.%m.%Y')}"


# --- БАЗА ДАННЫХ ---
async def init_db():
    global db_pool
    last_err = None
    for attempt in range(1, 5):
        try:
            db_pool = await asyncpg.create_pool(
                DATABASE_URL,
                min_size=1,
                max_size=3,
                max_inactive_connection_lifetime=30,
                command_timeout=15,
            )
            break
        except Exception as exc:
            last_err = exc
            logger.warning("Попытка подключения к БД %s/4 не удалась: %s", attempt, exc)
            await asyncio.sleep(2 * attempt)
    else:
        raise last_err

    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS owners (
                slug VARCHAR(50) PRIMARY KEY,
                tg_admin_id BIGINT NOT NULL,
                company_name VARCHAR(150) NOT NULL,
                phone VARCHAR(50) NOT NULL,
                currency VARCHAR(10) DEFAULT 'KZT',
                prices JSONB NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                paid_until TIMESTAMP
            );
        """)
        await conn.execute("ALTER TABLE owners ADD COLUMN IF NOT EXISTS paid_until TIMESTAMP;")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id SERIAL PRIMARY KEY,
                owner_slug VARCHAR(50) REFERENCES owners(slug),
                client_name VARCHAR(150),
                client_phone VARCHAR(50),
                tg_user_id BIGINT,
                calc_summary TEXT,
                total_price NUMERIC,
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)

        demo_prices = json.dumps({
            "brick_m3": 16000,
            "concrete_m3": 24000,
            "rebar_ton": 85000,
            "roof_m2": 6500,
        })
        trial_until = now_utc() + timedelta(days=365)
        await conn.execute("""
            INSERT INTO owners (slug, tg_admin_id, company_name, phone, currency, prices, is_active, paid_until)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, TRUE, $7)
            ON CONFLICT (slug) DO NOTHING;
        """, "demo", SUPER_ADMIN_ID, "Демо Строй Бригада", "+7 700 000 00 00", "KZT", demo_prices, trial_until)


async def get_owner_by_admin_id(tg_user_id: int):
    async with db_pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM owners WHERE tg_admin_id = $1 ORDER BY slug LIMIT 1",
            tg_user_id,
        )


async def extend_owner_subscription(slug: str, days: int) -> datetime:
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT paid_until FROM owners WHERE slug = $1", slug)
        current = now_utc()
        base = current
        if row and row["paid_until"] and row["paid_until"] > current:
            base = row["paid_until"]
        new_until = base + timedelta(days=days)
        await conn.execute(
            "UPDATE owners SET paid_until = $1, is_active = TRUE WHERE slug = $2",
            new_until,
            slug,
        )
        return new_until


# --- КЛАВИАТУРЫ ---
def get_super_admin_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="👷 Прорабы и доступ")],
            [KeyboardButton(text="➕ Добавить прораба (/add_owner)")],
        ],
        resize_keyboard=True,
    )


def get_foreman_owner_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="💳 Оплатить бота")],
            [KeyboardButton(text="🛠 Написать в техподдержку")],
        ],
        resize_keyboard=True,
    )


# --- СОСТОЯНИЯ ---
class AddOwnerFSM(StatesGroup):
    slug = State()
    tg_admin_id = State()
    company_name = State()
    phone = State()
    currency = State()
    prices = State()


class SupportFSM(StatesGroup):
    waiting_message = State()


# --- ДОБАВЛЕНИЕ ПРОРАБА СУПЕР-АДМИНОМ ---
@router.message(Command("add_owner"), F.from_user.id == SUPER_ADMIN_ID)
@router.message(F.text == "➕ Добавить прораба (/add_owner)", F.from_user.id == SUPER_ADMIN_ID)
async def cmd_add_owner(message: Message, state: FSMContext):
    await state.set_state(AddOwnerFSM.slug)
    await message.answer("Введите короткий код (slug) прораба на латинице (например: <code>arman</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.slug)
async def process_slug(message: Message, state: FSMContext):
    slug = message.text.strip().lower()
    await state.update_data(slug=slug)
    await state.set_state(AddOwnerFSM.tg_admin_id)
    await message.answer("Введите Telegram ID прораба или группы, куда слать заявки (число):")


@router.message(AddOwnerFSM.tg_admin_id)
async def process_admin_id(message: Message, state: FSMContext):
    if not message.text.strip().lstrip("-").isdigit():
        await message.answer("Нужно число (Telegram ID). Попробуйте ещё раз:")
        return
    await state.update_data(tg_admin_id=int(message.text.strip()))
    await state.set_state(AddOwnerFSM.company_name)
    await message.answer("Введите название бригады или компании (например: <code>Бригада Армана</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.company_name)
async def process_company(message: Message, state: FSMContext):
    await state.update_data(company_name=message.text.strip())
    await state.set_state(AddOwnerFSM.phone)
    await message.answer("Введите телефон прораба для связи:")


@router.message(AddOwnerFSM.phone)
async def process_phone(message: Message, state: FSMContext):
    await state.update_data(phone=message.text.strip())
    await state.set_state(AddOwnerFSM.currency)
    await message.answer("Введите валюту (<code>KZT</code>, <code>UZS</code>, <code>RUB</code> или <code>USD</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.currency)
async def process_currency(message: Message, state: FSMContext):
    await state.update_data(currency=message.text.strip().upper())
    await state.set_state(AddOwnerFSM.prices)
    await message.answer(
        "Введите 4 цены через пробел:\n"
        "<code>кладка_м3 бетон_м3 арматура_тонна кровля_м2</code>\n\n"
        "Пример: <code>16000 24000 85000 6500</code>",
        parse_mode="HTML",
    )


@router.message(AddOwnerFSM.prices)
async def process_prices(message: Message, state: FSMContext):
    parts = message.text.strip().split()
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        await message.answer("Нужно ровно 4 числа через пробел. Попробуйте ещё раз:")
        return

    data = await state.get_data()
    prices_dict = {
        "brick_m3": int(parts[0]),
        "concrete_m3": int(parts[1]),
        "rebar_ton": int(parts[2]),
        "roof_m2": int(parts[3]),
    }
    trial_until = now_utc() + timedelta(days=FREE_TRIAL_DAYS)

    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO owners (slug, tg_admin_id, company_name, phone, currency, prices, is_active, paid_until)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, TRUE, $7)
            ON CONFLICT (slug) DO UPDATE SET
                tg_admin_id = EXCLUDED.tg_admin_id,
                company_name = EXCLUDED.company_name,
                phone = EXCLUDED.phone,
                currency = EXCLUDED.currency,
                prices = EXCLUDED.prices,
                is_active = TRUE,
                paid_until = COALESCE(owners.paid_until, EXCLUDED.paid_until);
        """, data["slug"], data["tg_admin_id"], data["company_name"], data["phone"], data["currency"], json.dumps(prices_dict), trial_until)

    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start={data['slug']}"
    await state.clear()
    await message.answer(
        f"✅ <b>Прораб добавлен!</b>\n\n"
        f"Компания: {html.escape(data['company_name'])}\n"
        f"Пробный период: {FREE_TRIAL_DAYS} дн.\n"
        f"Персональная ссылка для клиентов:\n<code>{html.escape(ref_link)}</code>",
        parse_mode="HTML",
    )


# --- УПРАВЛЕНИЕ ПРОРАБАМИ (БЛОКИРОВКА / РАЗБЛОКИРОВКА СУПЕР-АДМИНОМ) ---
async def build_owners_kb() -> InlineKeyboardMarkup:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT slug, company_name, is_active, paid_until FROM owners WHERE slug != 'demo' ORDER BY slug")
    buttons = []
    for r in rows:
        ok = r["is_active"] and is_paid_active(r["paid_until"])
        icon = "🟢" if ok else "🔴"
        buttons.append([InlineKeyboardButton(text=f"{icon} {r['company_name']} ({r['slug']})", callback_data=f"own_view:{r['slug']}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(Command("owners"), F.from_user.id == SUPER_ADMIN_ID)
@router.message(F.text == "👷 Прорабы и доступ", F.from_user.id == SUPER_ADMIN_ID)
async def cmd_owners_list(message: Message):
    kb = await build_owners_kb()
    if not kb.inline_keyboard:
        await message.answer("Прорабов пока нет. Добавьте через /add_owner.", reply_markup=get_super_admin_kb())
        return
    await message.answer("Выберите прораба для управления доступом:", reply_markup=kb)


@router.callback_query(F.data.startswith("own_view:"), F.from_user.id == SUPER_ADMIN_ID)
async def cb_owner_view(callback: CallbackQuery):
    slug = callback.data.split(":", 1)[1]
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", slug)
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return

    toggle_text = "🚫 Заблокировать" if row["is_active"] else "✅ Разблокировать"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=toggle_text, callback_data=f"own_toggle:{slug}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="own_back")],
    ])
    await callback.message.edit_text(
        f"<b>{html.escape(row['company_name'])}</b> (<code>{html.escape(row['slug'])}</code>)\n"
        f"TG ID: <code>{row['tg_admin_id']}</code>\n"
        f"Оплата: {format_paid_status(row['paid_until'])}\n"
        f"Активен: {'Да 🟢' if row['is_active'] else 'Заблокирован 🔴'}",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("own_toggle:"), F.from_user.id == SUPER_ADMIN_ID)
async def cb_owner_toggle(callback: CallbackQuery):
    slug = callback.data.split(":", 1)[1]
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT is_active, tg_admin_id FROM owners WHERE slug = $1", slug)
        if not row:
            await callback.answer("Не найдено", show_alert=True)
            return
        new_active = not row["is_active"]
        await conn.execute("UPDATE owners SET is_active = $1 WHERE slug = $2", new_active, slug)

    try:
        msg = "✅ Ваш доступ к боту разблокирован администратором." if new_active else "⛔ Ваш доступ к боту заблокирован администратором."
        await bot.send_message(row["tg_admin_id"], msg)
    except Exception:
        pass

    await callback.answer("Статус обновлён")
    await cb_owner_view(callback)


@router.callback_query(F.data == "own_back", F.from_user.id == SUPER_ADMIN_ID)
async def cb_owner_back(callback: CallbackQuery):
    kb = await build_owners_kb()
    await callback.message.edit_text("Выберите прораба для управления доступом:", reply_markup=kb)
    await callback.answer()


# --- СТАРТ БОТА: ДЛЯ ПРОРАБА-ВЛАДЕЛЬЦА, СУПЕР-АДМИНА И КЛИЕНТОВ (?start=slug) ---
@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    if message.from_user.id == SUPER_ADMIN_ID and not command.args:
        await message.answer("Панель супер-администратора готова.", reply_markup=get_super_admin_kb())
        return

    owner_slug = (command.args or "").strip().lower()
    foreman_owner = await get_owner_by_admin_id(message.from_user.id)

    if foreman_owner and not owner_slug:
        if not foreman_owner["is_active"]:
            await message.answer("⛔ Ваш доступ к боту заблокирован администратором.")
            return
        status_txt = format_paid_status(foreman_owner["paid_until"])
        await message.answer(
            f"👋 <b>{html.escape(foreman_owner['company_name'])}</b>\n"
            f"Статус пользования ботом: {status_txt}",
            reply_markup=get_foreman_owner_kb(),
            parse_mode="HTML",
        )
        return

    target_slug = owner_slug or "demo"
    async with db_pool.acquire() as conn:
        owner = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", target_slug)
        if not owner:
            owner = await conn.fetchrow("SELECT * FROM owners WHERE slug = 'demo'")

    if not owner or not owner["is_active"] or not is_paid_active(owner["paid_until"]):
        await message.answer("⛔ Сервис расчёта для этой компании временно приостановлен.")
        return

    base_web = WEBAPP_URL.rstrip("/")
    sep = "&" if "?" in base_web else "?"
    webapp_full_url = f"{base_web}{sep}owner={owner['slug']}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧮 Открыть калькулятор сметы", web_app=WebAppInfo(url=webapp_full_url))]
    ])

    await message.answer(
        f"👋 Добро пожаловать в <b>{html.escape(owner['company_name'])}</b>!\n\n"
        f"Нажмите кнопку ниже, чтобы за 30 секунд рассчитать стоимость строительных работ и оставить заявку на замер.",
        reply_markup=kb,
        parse_mode="HTML",
    )


# --- ОПЛАТА ПРОРАБОМ ЗА ПОЛЬЗОВАНИЕ БОТОМ (НА СУПЕР-АДМИНА) ---
@router.message(F.text == "💳 Оплатить бота")
async def foreman_pay_menu(message: Message):
    owner = await get_owner_by_admin_id(message.from_user.id)
    if not owner:
        await message.answer("Ваш аккаунт не привязан к профилю прораба.")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{TARIFFS['sub_30']['title']} — {TARIFFS['sub_30']['amount']} ⭐️", callback_data=f"pay_own:{owner['slug']}:sub_30")],
        [InlineKeyboardButton(text=f"{TARIFFS['sub_90']['title']} — {TARIFFS['sub_90']['amount']} ⭐️", callback_data=f"pay_own:{owner['slug']}:sub_90")],
    ])
    await message.answer(
        f"<b>Оплата пользования ботом</b>\n\nСтатус: {format_paid_status(owner['paid_until'])}\nВыберите период:",
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("pay_own:"))
async def foreman_send_invoice(callback: CallbackQuery):
    _, slug, tariff_key = callback.data.split(":", 2)
    tariff = TARIFFS.get(tariff_key)
    if not tariff:
        await callback.answer("Тариф не найден", show_alert=True)
        return

    await callback.message.answer_invoice(
        title=tariff["title"],
        description=f"Продление доступа к боту ({slug}) на {tariff['days']} дней.",
        payload=f"{slug}:{tariff_key}",
        provider_token=PAYMENT_PROVIDER_TOKEN,
        currency=CURRENCY,
        prices=[LabeledPrice(label=tariff["title"], amount=tariff["amount"])],
    )
    await callback.answer()


@router.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message):
    payload = message.successful_payment.invoice_payload
    if ":" not in payload:
        return
    slug, tariff_key = payload.split(":", 1)
    tariff = TARIFFS.get(tariff_key, TARIFFS["sub_30"])
    new_until = await extend_owner_subscription(slug, tariff["days"])

    await message.answer(
        f"✅ <b>Оплата прошла успешно!</b>\n"
        f"Доступ продлён на <b>{tariff['days']} дн.</b> (до <b>{new_until.strftime('%d.%m.%Y')}</b>).",
        parse_mode="HTML",
    )
    await bot.send_message(
        SUPER_ADMIN_ID,
        f"💰 <b>Поступила оплата от прораба</b>\n"
        f"Профиль: <code>{html.escape(slug)}</code>\n"
        f"Тариф: {tariff['days']} дн. ({message.successful_payment.total_amount} {message.successful_payment.currency})\n"
        f"Оплачено до: <b>{new_until.strftime('%d.%m.%Y')}</b>",
        parse_mode="HTML",
    )


# --- ТЕХПОДДЕРЖКА (ПРОРАБ <-> СУПЕР-АДМИН) ---
@router.message(F.text == "🛠 Написать в техподдержку")
async def start_support(message: Message, state: FSMContext):
    owner = await get_owner_by_admin_id(message.from_user.id)
    if owner and not owner["is_active"]:
        await message.answer("⛔ Ваш доступ к боту заблокирован администратором.")
        return
    await state.set_state(SupportFSM.waiting_message)
    await message.answer("Опишите ваш вопрос или прикрепите фото/файл — мы передадим в техподдержку:")


@router.message(SupportFSM.waiting_message)
async def send_support_message(message: Message, state: FSMContext):
    await state.clear()
    header = (
        f"📩 <b>Обращение в техподдержку</b>\n"
        f"От: {html.escape(message.from_user.full_name)}\n"
        f"ID: <code>{message.from_user.id}</code>\n"
        f"<i>Ответьте на это сообщение (Reply), чтобы отправить ответ.</i>"
    )
    await bot.send_message(SUPER_ADMIN_ID, header, parse_mode="HTML")
    await message.copy_to(SUPER_ADMIN_ID)
    await message.answer("✅ Сообщение отправлено в техподдержку.")


@router.message(F.from_user.id == SUPER_ADMIN_ID, F.reply_to_message)
async def reply_support_message(message: Message):
    src_text = message.reply_to_message.text or message.reply_to_message.caption or ""
    if "ID:" not in src_text:
        return
    for line in src_text.splitlines():
        if line.startswith("ID:"):
            try:
                target_id = int(line.replace("ID:", "").strip())
                await bot.send_message(target_id, "💬 <b>Ответ от техподдержки:</b>", parse_mode="HTML")
                await message.copy_to(target_id)
                await message.answer("✅ Ответ отправлен.")
            except Exception as e:
                await message.answer(f"Ошибка: {e}")
            return


# --- FASTAPI ПРИЛОЖЕНИЕ И МОДЕЛИ ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    try:
        yield
    finally:
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
        if db_pool:
            await db_pool.close()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class LeadRequest(BaseModel):
    owner_slug: str
    client_name: str
    client_phone: str
    tg_user_id: Optional[int] = None
    calc_summary: str
    total_price: float


@app.get("/")
async def healthcheck():
    if INDEX_FILE.exists():
        return FileResponse(INDEX_FILE, media_type="text/html; charset=utf-8")
    return {"status": "ok"}


@app.head("/")
async def head_healthcheck():
    return Response(status_code=200)


@app.get("/api/config")
async def get_owner_config(owner: str = "demo"):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", owner.lower())
        if not row:
            raise HTTPException(status_code=404, detail="Owner not found")
        if not row["is_active"] or not is_paid_active(row["paid_until"]):
            raise HTTPException(status_code=403, detail="Subscription paused")

        return {
            "slug": row["slug"],
            "company_name": row["company_name"],
            "phone": row["phone"],
            "currency": row["currency"],
            "prices": json.loads(row["prices"]) if isinstance(row["prices"], str) else row["prices"],
        }


@app.post("/api/lead")
async def create_lead(lead: LeadRequest):
    async with db_pool.acquire() as conn:
        owner = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", lead.owner_slug.lower())
        if not owner or not owner["is_active"] or not is_paid_active(owner["paid_until"]):
            raise HTTPException(status_code=400, detail="Invalid or inactive owner")

        await conn.execute("""
            INSERT INTO leads (owner_slug, client_name, client_phone, tg_user_id, calc_summary, total_price)
            VALUES ($1, $2, $3, $4, $5, $6)
        """, lead.owner_slug.lower(), lead.client_name, lead.client_phone, lead.tg_user_id, lead.calc_summary, lead.total_price)

    text = (
        f"🔥 <b>Новая заявка из калькулятора!</b>\n\n"
        f"👤 <b>Клиент:</b> {html.escape(lead.client_name)}\n"
        f"📞 <b>Телефон:</b> {html.escape(lead.client_phone)}\n\n"
        f"📋 <b>Расчёт:</b>\n{html.escape(lead.calc_summary)}\n\n"
        f"💰 <b>Итого ориентировочно:</b> {lead.total_price:,.0f} {html.escape(owner['currency'])}"
    )
    try:
        await bot.send_message(chat_id=owner["tg_admin_id"], text=text, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Ошибка отправки прорабу: {e}")

    return {"status": "sent"}
