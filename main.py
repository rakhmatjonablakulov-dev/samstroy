import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# --- НАСТРОЙКИ (задаются в Environment Variables на Render) ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СВОЙ_ТОКЕН_БОТА")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://user:pass@host:5432/dbname")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://твой-ник.github.io/твой-репо/index.html")
SUPER_ADMIN_ID = int(os.getenv("SUPER_ADMIN_ID", "123456789"))  # Твой личный Telegram ID

logging.basicConfig(level=logging.INFO)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db_pool: Optional[asyncpg.Pool] = None


# --- БАЗА ДАННЫХ ---
async def init_db():
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL)
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS owners (
                slug VARCHAR(50) PRIMARY KEY,
                tg_admin_id BIGINT NOT NULL,
                company_name VARCHAR(150) NOT NULL,
                phone VARCHAR(50) NOT NULL,
                currency VARCHAR(10) DEFAULT 'KZT',
                prices JSONB NOT NULL,
                is_active BOOLEAN DEFAULT TRUE
            );
        """)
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
        # Добавляем тестового прораба 'demo', если база пустая
        demo_prices = json.dumps({
            "brick_m3": 16000,      # Кладка кирпича/газоблока за м3
            "concrete_m3": 24000,   # Бетонные работы / фундамент за м3
            "rebar_ton": 85000,     # Вязка арматуры за тонну
            "roof_m2": 6500         # Кровля за м2
        })
        await conn.execute("""
            INSERT INTO owners (slug, tg_admin_id, company_name, phone, currency, prices, is_active)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, TRUE)
            ON CONFLICT (slug) DO NOTHING;
        """, "demo", SUPER_ADMIN_ID, "Демо Строй Бригада", "+7 700 000 00 00", "KZT", demo_prices)


# --- FSM ДЛЯ ДОБАВЛЕНИЯ НОВОГО ПРОРАБА ЧЕРЕЗ БОТА ---
class AddOwnerFSM(StatesGroup):
    slug = State()
    tg_admin_id = State()
    company_name = State()
    phone = State()
    currency = State()
    prices = State()


@router.message(Command("add_owner"), F.from_user.id == SUPER_ADMIN_ID)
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
        parse_mode="HTML"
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
        "roof_m2": int(parts[3])
    }

    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO owners (slug, tg_admin_id, company_name, phone, currency, prices, is_active)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, TRUE)
            ON CONFLICT (slug) DO UPDATE SET
                tg_admin_id = EXCLUDED.tg_admin_id,
                company_name = EXCLUDED.company_name,
                phone = EXCLUDED.phone,
                currency = EXCLUDED.currency,
                prices = EXCLUDED.prices,
                is_active = TRUE;
        """, data["slug"], data["tg_admin_id"], data["company_name"], data["phone"], data["currency"], json.dumps(prices_dict))

    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start={data['slug']}"
    await state.clear()
    await message.answer(
        f"✅ <b>Прораб добавлен!</b>\n\n"
        f"Компания: {data['company_name']}\n"
        f"Персональная ссылка для клиентов:\n<code>{ref_link}</code>",
        parse_mode="HTML"
    )


# --- СТАРТ БОТА С DEEP LINK (?start=slug) ---
@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    owner_slug = (command.args or "demo").strip().lower()

    async with db_pool.acquire() as conn:
        owner = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", owner_slug)
        if not owner:
            owner_slug = "demo"
            owner = await conn.fetchrow("SELECT * FROM owners WHERE slug = 'demo'")

    if not owner["is_active"]:
        await message.answer("⛔ Сервис расчёта для этой компании временно приостановлен.")
        return

    webapp_full_url = f"{WEBAPP_URL}?owner={owner_slug}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧮 Открыть калькулятор сметы", web_app=WebAppInfo(url=webapp_full_url))]
    ])

    await message.answer(
        f"👋 Добро пожаловать в <b>{owner['company_name']}</b>!\n\n"
        f"Нажмите кнопку ниже, чтобы за 30 секунд рассчитать стоимость строительных работ и оставить заявку на замер.",
        reply_markup=kb,
        parse_mode="HTML"
    )


# --- FASTAPI ПРИЛОЖЕНИЕ И МОДЕЛИ ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    polling_task = asyncio.create_task(dp.start_polling(bot))
    yield
    polling_task.cancel()
    await bot.session.close()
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
    return {"status": "ok"}


@app.get("/api/config")
async def get_owner_config(owner: str = "demo"):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", owner.lower())
        if not row:
            raise HTTPException(status_code=404, detail="Owner not found")
        if not row["is_active"]:
            raise HTTPException(status_code=403, detail="Subscription paused")

        return {
            "slug": row["slug"],
            "company_name": row["company_name"],
            "phone": row["phone"],
            "currency": row["currency"],
            "prices": json.loads(row["prices"]) if isinstance(row["prices"], str) else row["prices"]
        }


@app.post("/api/lead")
async def create_lead(lead: LeadRequest):
    async with db_pool.acquire() as conn:
        owner = await conn.fetchrow("SELECT * FROM owners WHERE slug = $1", lead.owner_slug.lower())
        if not owner or not owner["is_active"]:
            raise HTTPException(status_code=400, detail="Invalid or inactive owner")

        await conn.execute("""
            INSERT INTO leads (owner_slug, client_name, client_phone, tg_user_id, calc_summary, total_price)
            VALUES ($1, $2, $3, $4, $5, $6)
        """, lead.owner_slug.lower(), lead.client_name, lead.client_phone, lead.tg_user_id, lead.calc_summary, lead.total_price)

    # Мгновенная отправка заявки прорабу в Telegram
    text = (
        f"🔥 <b>Новая заявка из калькулятора!</b>\n\n"
        f"👤 <b>Клиент:</b> {lead.client_name}\n"
        f"📞 <b>Телефон:</b> {lead.client_phone}\n\n"
        f"📋 <b>Расчёт:</b>\n{lead.calc_summary}\n\n"
        f"💰 <b>Итого ориентировочно:</b> {lead.total_price:,.0f} {owner['currency']}"
    )
    try:
        await bot.send_message(chat_id=owner["tg_admin_id"], text=text, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Ошибка отправки прорабу: {e}")

    return {"status": "sent"}
