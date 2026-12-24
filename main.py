import asyncio
import html
import json
import logging
import os
import re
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
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

# --- НАСТРОЙКИ (задаются в Environment Variables на Render) ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СВОЙ_ТОКЕН_БОТА")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://user:pass@host:5432/dbname")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://samstroy.onrender.com")
SUPER_ADMIN_ID = int(os.getenv("SUPER_ADMIN_ID", "123456789"))

WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook/telegram")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# Оплата от прорабов супер-админу (Telegram Stars = "XTR", provider_token = "")
PAYMENT_PROVIDER_TOKEN = os.getenv("PAYMENT_PROVIDER_TOKEN", "")
CURRENCY = os.getenv("CURRENCY", "XTR")
FREE_TRIAL_DAYS = 7

DEFAULT_PRICES = {
    "brick_m3": 16000,
    "concrete_m3": 24000,
    "rebar_ton": 85000,
    "roof_m2": 6500,
}

TARIFFS = {
    "sub_30": {"title": "Доступ к боту — 30 дней", "days": 30, "amount": 100},
    "sub_90": {"title": "Доступ к боту — 90 дней", "days": 90, "amount": 270},
}

logging.basicConfig(level=logging.INFO)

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


def normalize_contact(raw: str, kind: str) -> str:
    val = raw.strip()
    if not val or val in {"-", "нет", "skip"}:
        return ""
    if kind == "telegram":
        if val.startswith("http"):
            return val
        return "@" + val.lstrip("@")
    if kind == "whatsapp":
        digits = "".join(ch for ch in val if ch.isdigit())
        return f"https://wa.me/{digits}" if digits else val
    return val


def build_webhook_url() -> str:
    base_web = WEBAPP_URL.rstrip("/")
    path = WEBHOOK_PATH if WEBHOOK_PATH.startswith("/") else f"/{WEBHOOK_PATH}"
    return f"{base_web}{path}"


# --- БАЗА ДАННЫХ (SUPABASE POSTGRESQL) ---
async def init_db():
    global db_pool
    db_pool = await asyncpg.create_pool(
        DATABASE_URL,
        ssl="require",
        min_size=1,
        max_size=5,
        statement_cache_size=0,
    )
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS owners (
                slug VARCHAR(50) PRIMARY KEY,
                tg_admin_id BIGINT NOT NULL,
                company_name VARCHAR(150) NOT NULL,
                phone VARCHAR(50) NOT NULL,
                telegram VARCHAR(100) DEFAULT '',
                whatsapp VARCHAR(150) DEFAULT '',
                currency VARCHAR(16) DEFAULT 'KZT',
                prices JSONB NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                paid_until TIMESTAMP
            );
        """)
        await conn.execute("ALTER TABLE owners ADD COLUMN IF NOT EXISTS paid_until TIMESTAMP;")
        await conn.execute("ALTER TABLE owners ADD COLUMN IF NOT EXISTS telegram VARCHAR(100) DEFAULT '';")
        await conn.execute("ALTER TABLE owners ADD COLUMN IF NOT EXISTS whatsapp VARCHAR(150) DEFAULT '';")
        await conn.execute("ALTER TABLE owners ALTER COLUMN currency TYPE VARCHAR(16);")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id SERIAL PRIMARY KEY,
                owner_slug VARCHAR(50) REFERENCES owners(slug) ON DELETE SET NULL,
                client_name VARCHAR(150),
                client_phone VARCHAR(50),
                tg_user_id BIGINT,
                calc_summary TEXT,
                total_price NUMERIC,
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_users (
                tg_user_id BIGINT PRIMARY KEY,
                username VARCHAR(100),
                full_name VARCHAR(200),
                role VARCHAR(30) DEFAULT 'client',
                first_seen TIMESTAMP DEFAULT NOW(),
                last_seen TIMESTAMP DEFAULT NOW()
            );
        """)

        demo_prices = json.dumps(DEFAULT_PRICES)
        trial_until = now_utc() + timedelta(days=365)
        await conn.execute("""
            INSERT INTO owners (slug, tg_admin_id, company_name, phone, telegram, whatsapp, currency, prices, is_active, paid_until)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, TRUE, $9)
            ON CONFLICT (slug) DO NOTHING;
        """, "demo", SUPER_ADMIN_ID, "Демо Строй Бригада", "+7 700 000 00 00", "", "", "KZT", demo_prices, trial_until)


async def track_user(message: Message, role: Optional[str] = None):
    user = message.from_user
    if not user:
        return
    resolved_role = role
    if not resolved_role:
        if user.id == SUPER_ADMIN_ID:
            resolved_role = "super_admin"
        else:
            async with db_pool.acquire() as conn:
                owner = await conn.fetchrow("SELECT 1 FROM owners WHERE tg_admin_id = $1 LIMIT 1", user.id)
            resolved_role = "owner" if owner else "client"

    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO bot_users (tg_user_id, username, full_name, role, first_seen, last_seen)
            VALUES ($1, $2, $3, $4, NOW(), NOW())
            ON CONFLICT (tg_user_id) DO UPDATE SET
                username = COALESCE(EXCLUDED.username, bot_users.username),
                full_name = COALESCE(EXCLUDED.full_name, bot_users.full_name),
                role = CASE WHEN bot_users.role = 'super_admin' THEN 'super_admin' ELSE EXCLUDED.role END,
                last_seen = NOW();
        """, user.id, user.username, user.full_name, resolved_role)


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
            [KeyboardButton(text="📊 Статистика"), KeyboardButton(text="👷 Прорабы и доступ")],
            [KeyboardButton(text="📣 Рассылка"), KeyboardButton(text="➕ Добавить прораба (/add_owner)")],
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
    telegram = State()
    whatsapp = State()
    currency = State()


class BroadcastFSM(StatesGroup):
    waiting_message = State()


class SupportFSM(StatesGroup):
    waiting_message = State()


# --- ОТМЕНА СОСТОЯНИЯ ---
@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await track_user(message)
    current_state = await state.get_state()
    if current_state is None:
        await message.answer("Нет активного действия.")
        return
    await state.clear()
    kb = get_super_admin_kb() if message.from_user.id == SUPER_ADMIN_ID else None
    await message.answer("Действие отменено.", reply_markup=kb)


# --- СТАТИСТИКА СУПЕР-АДМИНА ---
async def build_stats_text() -> str:
    current = now_utc()
    day_ago = current - timedelta(days=1)
    week_ago = current - timedelta(days=7)

    async with db_pool.acquire() as conn:
        total_users = await conn.fetchval("SELECT COUNT(*) FROM bot_users") or 0
        active_users_7d = await conn.fetchval("SELECT COUNT(*) FROM bot_users WHERE last_seen >= $1", week_ago) or 0
        active_users_24h = await conn.fetchval("SELECT COUNT(*) FROM bot_users WHERE last_seen >= $1", day_ago) or 0

        role_rows = await conn.fetch("SELECT role, COUNT(*) AS cnt FROM bot_users GROUP BY role")
        roles_map = {r["role"]: r["cnt"] for r in role_rows}

        owners = await conn.fetch("SELECT slug, is_active, paid_until FROM owners WHERE slug != 'demo'")
        total_owners = len(owners)
        active_owners = sum(1 for o in owners if o["is_active"])
        paid_owners = sum(1 for o in owners if o["is_active"] and is_paid_active(o["paid_until"]))
        expired_owners = sum(1 for o in owners if not is_paid_active(o["paid_until"]))

        leads_total = await conn.fetchval("SELECT COUNT(*) FROM leads") or 0
        leads_7d = await conn.fetchval("SELECT COUNT(*) FROM leads WHERE created_at >= $1", week_ago) or 0
        leads_24h = await conn.fetchval("SELECT COUNT(*) FROM leads WHERE created_at >= $1", day_ago) or 0
        unique_lead_clients = await conn.fetchval(
            "SELECT COUNT(DISTINCT COALESCE(tg_user_id::text, client_phone)) FROM leads"
        ) or 0

        sums_rows = await conn.fetch("""
            SELECT COALESCE(o.currency, '—') AS currency, COUNT(l.id) AS cnt, COALESCE(SUM(l.total_price), 0) AS total
            FROM leads l
            LEFT JOIN owners o ON o.slug = l.owner_slug
            GROUP BY COALESCE(o.currency, '—')
            ORDER BY total DESC
        """)

    sums_lines = []
    for s in sums_rows:
        sums_lines.append(f"• {html.escape(str(s['currency']))}: {s['cnt']} заяв., ~{float(s['total']):,.0f}")
    sums_block = "\n".join(sums_lines) if sums_lines else "• Заявок пока нет"

    return (
        "📊 <b>Статистика платформы</b>\n\n"
        "👥 <b>Пользователи бота:</b>\n"
        f"• Всего: <b>{total_users}</b>\n"
        f"• За 24 часа: <b>{active_users_24h}</b> | За 7 дней: <b>{active_users_7d}</b>\n"
        f"• Прорабы: <b>{roles_map.get('owner', 0)}</b> | Клиенты: <b>{roles_map.get('client', 0)}</b>\n\n"
        "👷 <b>Прорабы (без demo):</b>\n"
        f"• Всего: <b>{total_owners}</b> | Активных: <b>{active_owners}</b>\n"
        f"• С оплатой: <b>{paid_owners}</b> | Без оплаты/просрочено: <b>{expired_owners}</b>\n\n"
        "📩 <b>Заявки из калькулятора:</b>\n"
        f"• Всего: <b>{leads_total}</b> (24ч: <b>{leads_24h}</b>, 7д: <b>{leads_7d}</b>)\n"
        f"• Уникальных клиентов: <b>{unique_lead_clients}</b>\n\n"
        f"💰 <b>Объём заявок по валютам:</b>\n{sums_block}"
    )


@router.message(Command("stats"), F.from_user.id == SUPER_ADMIN_ID)
@router.message(F.text == "📊 Статистика", F.from_user.id == SUPER_ADMIN_ID)
async def cmd_stats(message: Message, state: FSMContext):
    await state.clear()
    await track_user(message, "super_admin")
    text = await build_stats_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="stats_refresh")],
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "stats_refresh", F.from_user.id == SUPER_ADMIN_ID)
async def cb_stats_refresh(callback: CallbackQuery):
    text = await build_stats_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="stats_refresh")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await callback.answer("Обновлено")


# --- РАССЫЛКА (ОБЩАЯ И ОТДЕЛЬНАЯ) ---
@router.message(Command("broadcast"), F.from_user.id == SUPER_ADMIN_ID)
@router.message(F.text == "📣 Рассылка", F.from_user.id == SUPER_ADMIN_ID)
async def cmd_broadcast(message: Message, state: FSMContext):
    await state.clear()
    await track_user(message, "super_admin")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌍 Всем пользователям", callback_data="bc_target:all")],
        [InlineKeyboardButton(text="👷 Всем прорабам", callback_data="bc_target:owners")],
        [InlineKeyboardButton(text="👤 Только клиентам", callback_data="bc_target:clients")],
        [InlineKeyboardButton(text="🎯 Конкретному прорабу", callback_data="bc_pick_owner")],
    ])
    await message.answer("Выберите аудиторию для рассылки:", reply_markup=kb)


@router.callback_query(F.data == "bc_pick_owner", F.from_user.id == SUPER_ADMIN_ID)
async def cb_bc_pick_owner(callback: CallbackQuery):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT slug, company_name FROM owners WHERE slug != 'demo' ORDER BY slug")
    if not rows:
        await callback.answer("Прорабов пока нет", show_alert=True)
        return
    buttons = [
        [InlineKeyboardButton(text=f"✉️ {r['company_name']} ({r['slug']})", callback_data=f"bc_target:owner:{r['slug']}")]
        for r in rows
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="bc_back")])
    await callback.message.edit_text(
        "Выберите прораба для отдельной отправки:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


@router.callback_query(F.data == "bc_back", F.from_user.id == SUPER_ADMIN_ID)
async def cb_bc_back(callback: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌍 Всем пользователям", callback_data="bc_target:all")],
        [InlineKeyboardButton(text="👷 Всем прорабам", callback_data="bc_target:owners")],
        [InlineKeyboardButton(text="👤 Только клиентам", callback_data="bc_target:clients")],
        [InlineKeyboardButton(text="🎯 Конкретному прорабу", callback_data="bc_pick_owner")],
    ])
    await callback.message.edit_text("Выберите аудиторию для рассылки:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("bc_target:"), F.from_user.id == SUPER_ADMIN_ID)
async def cb_bc_target(callback: CallbackQuery, state: FSMContext):
    target = callback.data.split(":", 1)[1]
    label_map = {
        "all": "ВСЕМ пользователям",
        "owners": "ВСЕМ прорабам",
        "clients": "ВСЕМ клиентам",
    }
    if target.startswith("owner:"):
        slug = target.split(":", 1)[1]
        label = f"прорабу ({slug})"
    else:
        label = label_map.get(target, target)

    await state.set_state(BroadcastFSM.waiting_message)
    await state.update_data(target=target, label=label)
    await callback.message.answer(
        f"Отправьте сообщение для рассылки (<b>{html.escape(label)}</b>).\n"
        "Можно текст, фото, видео или файл.\n\n"
        "Для отмены: /cancel",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(BroadcastFSM.waiting_message, F.from_user.id == SUPER_ADMIN_ID)
async def process_broadcast_send(message: Message, state: FSMContext):
    data = await state.get_data()
    target = data["target"]
    label = data["label"]
    await state.clear()

    recipient_ids = set()
    async with db_pool.acquire() as conn:
        if target == "all":
            rows = await conn.fetch("SELECT tg_user_id FROM bot_users")
            recipient_ids.update(r["tg_user_id"] for r in rows)
            own_rows = await conn.fetch("SELECT tg_admin_id FROM owners WHERE slug != 'demo'")
            recipient_ids.update(r["tg_admin_id"] for r in own_rows)
        elif target == "owners":
            own_rows = await conn.fetch("SELECT tg_admin_id FROM owners WHERE slug != 'demo'")
            recipient_ids.update(r["tg_admin_id"] for r in own_rows)
            role_rows = await conn.fetch("SELECT tg_user_id FROM bot_users WHERE role = 'owner'")
            recipient_ids.update(r["tg_user_id"] for r in role_rows)
        elif target == "clients":
            rows = await conn.fetch("SELECT tg_user_id FROM bot_users WHERE role = 'client'")
            recipient_ids.update(r["tg_user_id"] for r in rows)
        elif target.startswith("owner:"):
            slug = target.split(":", 1)[1]
            row = await conn.fetchrow("SELECT tg_admin_id FROM owners WHERE slug = $1", slug)
            if row:
                recipient_ids.add(row["tg_admin_id"])

    recipient_ids.discard(SUPER_ADMIN_ID)
    if not recipient_ids:
        await message.answer("Получатели для этой аудитории не найдены.", reply_markup=get_super_admin_kb())
        return

    sent = 0
    failed = 0
    for uid in recipient_ids:
        try:
            await message.copy_to(chat_id=uid)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await message.answer(
        f"✅ <b>Рассылка завершена</b> ({html.escape(label)})\n"
        f"• Отправлено: <b>{sent}</b>\n"
        f"• Ошибок: <b>{failed}</b>",
        parse_mode="HTML",
        reply_markup=get_super_admin_kb(),
    )


# --- ДОБАВЛЕНИЕ ПРОРАБА СУПЕР-АДМИНОМ ---
@router.message(Command("add_owner"), F.from_user.id == SUPER_ADMIN_ID)
@router.message(F.text == "➕ Добавить прораба (/add_owner)", F.from_user.id == SUPER_ADMIN_ID)
async def cmd_add_owner(message: Message, state: FSMContext):
    await track_user(message, "super_admin")
    await state.set_state(AddOwnerFSM.slug)
    await message.answer(
        "Введите короткий код (slug) прораба на латинице (например: <code>arman</code>)\n"
        "Для отмены: /cancel",
        parse_mode="HTML",
    )


@router.message(AddOwnerFSM.slug)
async def process_slug(message: Message, state: FSMContext):
    slug = message.text.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{2,40}", slug) or slug == "demo":
        await message.answer(
            "Slug должен содержать только латиницу, цифры, <code>-</code> или <code>_</code> (2–40 символов) и не быть <code>demo</code>:",
            parse_mode="HTML",
        )
        return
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
    await message.answer("Введите имя прораба или название бригады (например: <code>Бригада Армана</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.company_name)
async def process_company(message: Message, state: FSMContext):
    await state.update_data(company_name=message.text.strip()[:140])
    await state.set_state(AddOwnerFSM.phone)
    await message.answer("Введите номер телефона прораба:")


@router.message(AddOwnerFSM.phone)
async def process_phone(message: Message, state: FSMContext):
    await state.update_data(phone=message.text.strip()[:45])
    await state.set_state(AddOwnerFSM.telegram)
    await message.answer("Введите Telegram прораба (например: <code>@arman_stroy</code> или <code>-</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.telegram)
async def process_telegram(message: Message, state: FSMContext):
    tg_contact = normalize_contact(message.text, "telegram")
    await state.update_data(telegram=tg_contact[:95])
    await state.set_state(AddOwnerFSM.whatsapp)
    await message.answer("Введите WhatsApp прораба (номер или ссылка, или <code>-</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.whatsapp)
async def process_whatsapp(message: Message, state: FSMContext):
    wa_contact = normalize_contact(message.text, "whatsapp")
    await state.update_data(whatsapp=wa_contact[:145])
    await state.set_state(AddOwnerFSM.currency)
    await message.answer("Введите валюту (<code>KZT</code>, <code>UZS</code>, <code>RUB</code> или <code>USD</code>):", parse_mode="HTML")


@router.message(AddOwnerFSM.currency)
async def process_currency(message: Message, state: FSMContext):
    currency = message.text.strip().upper()
    if not re.fullmatch(r"[A-Z]{3,5}", currency):
        await message.answer(
            "Неверный формат валюты. Введите код из 3–5 букв латиницы (например: <code>KZT</code>, <code>UZS</code>, <code>RUB</code>, <code>USD</code>):",
            parse_mode="HTML",
        )
        return

    data = await state.get_data()
    trial_until = now_utc() + timedelta(days=FREE_TRIAL_DAYS)

    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO owners (slug, tg_admin_id, company_name, phone, telegram, whatsapp, currency, prices, is_active, paid_until)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, TRUE, $9)
            ON CONFLICT (slug) DO UPDATE SET
                tg_admin_id = EXCLUDED.tg_admin_id,
                company_name = EXCLUDED.company_name,
                phone = EXCLUDED.phone,
                telegram = EXCLUDED.telegram,
                whatsapp = EXCLUDED.whatsapp,
                currency = EXCLUDED.currency,
                prices = COALESCE(owners.prices, EXCLUDED.prices),
                is_active = TRUE,
                paid_until = COALESCE(owners.paid_until, EXCLUDED.paid_until);
        """, data["slug"], data["tg_admin_id"], data["company_name"], data["phone"], data["telegram"], data["whatsapp"], currency, json.dumps(DEFAULT_PRICES), trial_until)

    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start={data['slug']}"
    base_web = WEBAPP_URL.rstrip("/")
    project_link = f"{base_web}/?owner={data['slug']}"
    demo_link = f"{base_web}/?owner=demo"
    await state.clear()

    foreman_delivered = False
    foreman_msg = (
        f"👋 <b>{html.escape(data['company_name'])}</b>, ваш профиль активирован!\n\n"
        f"Пробный период: <b>{FREE_TRIAL_DAYS} дн.</b> (до <b>{trial_until.strftime('%d.%m.%Y')}</b>)\n"
        f"Ваша ссылка для клиентов:\n<code>{html.escape(ref_link)}</code>\n\n"
        f"Нажмите /start, чтобы открыть меню оплаты и техподдержки."
    )
    try:
        await bot.send_message(data["tg_admin_id"], foreman_msg, parse_mode="HTML")
        foreman_delivered = True
    except Exception as e:
        logging.warning(f"Не удалось отправить ссылку прорабу {data['tg_admin_id']}: {e}")

    contacts_lines = [f"• Тел: <code>{html.escape(data['phone'])}</code>"]
    if data["telegram"]:
        contacts_lines.append(f"• TG: <code>{html.escape(data['telegram'])}</code>")
    if data["whatsapp"]:
        contacts_lines.append(f"• WA: {html.escape(data['whatsapp'])}")

    delivery_status = (
        "✅ Ссылка уже отправлена прорабу в Telegram."
        if foreman_delivered
        else "⚠️ Не удалось отправить в TG (прораб ещё не запускал бота). Перешлите текст ниже:"
    )

    await message.answer(
        f"✅ <b>Прораб добавлен!</b>\n\n"
        f"Имя / компания: {html.escape(data['company_name'])}\n"
        + "\n".join(contacts_lines)
        + f"\n• Валюта: <code>{html.escape(currency)}</code>\n"
        f"• Пробный период: {FREE_TRIAL_DAYS} дн.\n\n"
        f"{delivery_status}\n\n"
        f"<b>Текст для отправки прорабу:</b>\n"
        f"<code>{html.escape(ref_link)}</code>\n\n"
        f"<b>Калькулятор прораба (samstroy):</b>\n"
        f"<code>{html.escape(project_link)}</code>\n"
        f"<b>Проект samstroy (демо):</b>\n"
        f"<code>{html.escape(demo_link)}</code>",
        parse_mode="HTML",
        reply_markup=get_super_admin_kb(),
    )


# --- УПРАВЛЕНИЕ ПРОРАБАМИ ---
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
async def cmd_owners_list(message: Message, state: FSMContext):
    await state.clear()
    await track_user(message, "super_admin")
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
        lead_stats = await conn.fetchrow(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_price), 0) AS total FROM leads WHERE owner_slug = $1",
            slug,
        )

    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start={row['slug']}"

    toggle_text = "🚫 Заблокировать" if row["is_active"] else "✅ Разблокировать"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=toggle_text, callback_data=f"own_toggle:{slug}"),
            InlineKeyboardButton(text="✉️ Написать", callback_data=f"bc_target:owner:{slug}"),
        ],
        [
            InlineKeyboardButton(text="➕ 30 дн.", callback_data=f"own_ext:{slug}:30"),
            InlineKeyboardButton(text="➕ 90 дн.", callback_data=f"own_ext:{slug}:90"),
        ],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"own_del:{slug}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="own_back")],
    ])
    tg_txt = row["telegram"] or "—"
    wa_txt = row["whatsapp"] or "—"
    await callback.message.edit_text(
        f"<b>{html.escape(row['company_name'])}</b> (<code>{html.escape(row['slug'])}</code>)\n"
        f"TG ID: <code>{row['tg_admin_id']}</code> | Тел: <code>{html.escape(row['phone'])}</code>\n"
        f"TG: <code>{html.escape(tg_txt)}</code> | WA: {html.escape(wa_txt)}\n"
        f"Ссылка: <code>{html.escape(ref_link)}</code>\n"
        f"Валюта: <code>{html.escape(row['currency'])}</code>\n"
        f"Оплата: {format_paid_status(row['paid_until'])}\n"
        f"Активен: {'Да 🟢' if row['is_active'] else 'Заблокирован 🔴'}\n"
        f"Заявок: <b>{lead_stats['cnt']}</b> (~{float(lead_stats['total']):,.0f} {html.escape(row['currency'])})",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("own_ext:"), F.from_user.id == SUPER_ADMIN_ID)
async def cb_owner_extend(callback: CallbackQuery):
    _, slug, days_str = callback.data.split(":", 2)
    days = int(days_str)
    new_until = await extend_owner_subscription(slug, days)
    await callback.answer(f"+{days} дн. (до {new_until.strftime('%d.%m.%Y')})")
    await cb_owner_view(callback)


@router.callback_query(F.data.startswith("own_del:"), F.from_user.id == SUPER_ADMIN_ID)
async def cb_owner_delete(callback: CallbackQuery):
    slug = callback.data.split(":", 1)[1]
    if slug == "demo":
        await callback.answer("Нельзя удалить demo", show_alert=True)
        return
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM owners WHERE slug = $1", slug)
    await callback.answer("Прораб удалён")
    await cb_owner_back(callback)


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


# --- СТАРТ БОТА ---
@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    await track_user(message)

    if message.from_user.id == SUPER_ADMIN_ID and not command.args:
        await message.answer("Панель супер-администратора готова.", reply_markup=get_super_admin_kb())
        return

    owner_slug = (command.args or "").strip().lower()
    foreman_owner = await get_owner_by_admin_id(message.from_user.id)

    if foreman_owner and not owner_slug:
        if not foreman_owner["is_active"]:
            await message.answer("⛔ Ваш доступ к боту заблокирован администратором.")
            return
        bot_info = await bot.get_me()
        ref_link = f"https://t.me/{bot_info.username}?start={foreman_owner['slug']}"
        status_txt = format_paid_status(foreman_owner["paid_until"])
        await message.answer(
            f"👋 <b>{html.escape(foreman_owner['company_name'])}</b>\n"
            f"Статус пользования ботом: {status_txt}\n"
            f"Ссылка для клиентов:\n<code>{html.escape(ref_link)}</code>",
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


# --- ОПЛАТА ПРОРАБОМ ---
@router.message(F.text == "💳 Оплатить бота")
async def foreman_pay_menu(message: Message):
    await track_user(message, "owner")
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


# --- ТЕХПОДДЕРЖКА ---
@router.message(F.text == "🛠 Написать в техподдержку")
async def start_support(message: Message, state: FSMContext):
    await track_user(message)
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


# --- FASTAPI ПРИЛОЖЕНИЕ (WEBHOOK + SUPABASE) ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    webhook_url = build_webhook_url()
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET or None,
        drop_pending_updates=False,
    )
    logging.info("Webhook установлен: %s", webhook_url)
    try:
        yield
    finally:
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


@app.post(WEBHOOK_PATH)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    data = await request.json()
    await dp.feed_raw_update(bot, data)
    return {"ok": True}


@app.get("/health")
async def health_check():
    if not db_pool:
        raise HTTPException(status_code=503, detail="DB pool not initialized")
    async with db_pool.acquire() as conn:
        await conn.fetchval("SELECT 1")
    return {"status": "ok"}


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
            "telegram": row["telegram"],
            "whatsapp": row["whatsapp"],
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

        if lead.tg_user_id:
            await conn.execute("""
                INSERT INTO bot_users (tg_user_id, full_name, role, first_seen, last_seen)
                VALUES ($1, $2, 'client', NOW(), NOW())
                ON CONFLICT (tg_user_id) DO UPDATE SET last_seen = NOW();
            """, lead.tg_user_id, lead.client_name)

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
