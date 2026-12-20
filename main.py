import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    LabeledPrice,
    PreCheckoutQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    Update,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_TG_ID = int(os.getenv("ADMIN_TG_ID", "0") or "0")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://rakhmatjonablakulov-dev.github.io/").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set in environment variables")

TARIFFS = {
    "month_30": {
        "id": "month_30",
        "title": "30 дней — Базовый",
        "days": 30,
        "stars": 150,
        "fiat_kzt": 1500,
        "description": "Доступ к калькулятору дома, чертежам и выгрузке сметы на 30 дней.",
    },
    "quarter_90": {
        "id": "quarter_90",
        "title": "90 дней — Прораб",
        "days": 90,
        "stars": 390,
        "fiat_kzt": 3900,
        "description": "Расширенный доступ для прораба и бригады на 90 дней.",
    },
    "year_365": {
        "id": "year_365",
        "title": "365 дней — Бригада PRO",
        "days": 365,
        "stars": 1200,
        "fiat_kzt": 12000,
        "description": "Годовой доступ ко всем функциям бота и Mini App.",
    },
}

OWNER_CONFIGS = {
    "demo": {
        "company_name": "СТРОЙ ДОМ САМ • БРИГАДА И ПЛАН",
        "phone": "+7 777 123 45 67",
        "currency": "KZT",
        "support_url": "https://t.me/raxmataka1",
        "prices": {
            "brick_m3": 6840,
            "concrete_m3": 24000,
            "rebar_ton": 360000,
            "roof_m2": 4900,
        },
    }
}

# В продакшене перенесите в PostgreSQL (asyncpg)
SUBSCRIPTIONS_STORE: dict[int, dict] = {}
LEADS_STORE: list[dict] = []

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)


def grant_subscription(user_id: int, plan_id: str, charge_id: str) -> datetime:
    plan = TARIFFS.get(plan_id, TARIFFS["month_30"])
    now = datetime.now(timezone.utc)
    current = SUBSCRIPTIONS_STORE.get(user_id)
    base_dt = now
    if current and current.get("expires_at"):
        prev_dt = datetime.fromisoformat(current["expires_at"])
        if prev_dt > now:
            base_dt = prev_dt
    expires_at = base_dt + timedelta(days=plan["days"])
    SUBSCRIPTIONS_STORE[user_id] = {
        "plan_id": plan["id"],
        "plan_title": plan["title"],
        "expires_at": expires_at.isoformat(),
        "last_charge_id": charge_id,
    }
    return expires_at


async def send_stars_invoice_to_chat(chat_id: int, plan_id: str, owner_slug: str = "demo") -> None:
    plan = TARIFFS.get(plan_id)
    if not plan:
        raise ValueError("Unknown tariff")
    payload = json.dumps({"plan_id": plan["id"], "owner": owner_slug}, separators=(",", ":"))
    prices = [LabeledPrice(label=plan["title"][:32], amount=plan["stars"])]
    await bot.send_invoice(
        chat_id=chat_id,
        title=plan["title"][:32],
        description=plan["description"][:255],
        payload=payload[:128],
        provider_token="",  # Пустая строка для Telegram Stars (XTR)
        currency="XTR",
        prices=prices,
    )


def tariffs_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for p in TARIFFS.values():
        rows.append([
            InlineKeyboardButton(
                text=f"{p['title']} — {p['stars']} ⭐",
                callback_data=f"buy_stars:{p['id']}",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📐 Открыть калькулятор и план", url=WEBAPP_URL)],
            [InlineKeyboardButton(text="⭐ Тарифы (Stars)", callback_data="open_tariffs")],
        ]
    )
    await message.answer(
        "👋 Привет! Здесь можно расчитать дом, подвигать комнаты на плане и оплатить тариф.\n"
        "Команды: /tariffs — выбор тарифа и оплата Stars.",
        reply_markup=kb,
    )


@router.callback_query(F.data == "open_tariffs")
async def cb_open_tariffs(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    await callback.message.answer(
        "⭐ <b>Тарифные планы</b>\nВыберите тариф для оплаты через Telegram Stars:",
        parse_mode="HTML",
        reply_markup=tariffs_keyboard(),
    )
    await callback.answer()


@router.message(Command("tariffs"))
async def cmd_tariffs(message: Message) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    sub = SUBSCRIPTIONS_STORE.get(user_id)
    status_line = "Статус: активной подписки пока нет."
    if sub:
        exp = datetime.fromisoformat(sub["expires_at"]).strftime("%Y-%m-%d %H:%M UTC")
        status_line = f"Статус: <b>{sub['plan_title']}</b> до <code>{exp}</code>."

    await message.answer(
        f"⭐ <b>Тарифные планы</b>\n{status_line}\n\nВыберите тариф для оплаты через Telegram Stars:",
        parse_mode="HTML",
        reply_markup=tariffs_keyboard(),
    )


@router.callback_query(F.data.startswith("buy_stars:"))
async def cb_buy_stars(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        return
    plan_id = callback.data.split(":", 1)[1]
    if plan_id not in TARIFFS:
        await callback.answer("Тариф не найден", show_alert=True)
        return
    await send_stars_invoice_to_chat(callback.from_user.id, plan_id)
    await callback.answer("Счёт в Telegram Stars отправлен в чат")


@router.pre_checkout_query()
async def handle_pre_checkout_query(pre_checkout_query: PreCheckoutQuery) -> None:
    try:
        data = json.loads(pre_checkout_query.invoice_payload or "{}")
        plan_id = data.get("plan_id")
        plan = TARIFFS.get(plan_id)
        if not plan or pre_checkout_query.currency != "XTR" or pre_checkout_query.total_amount != plan["stars"]:
            await pre_checkout_query.answer(ok=False, error_message="Некорректные параметры счёта.")
            return
        await pre_checkout_query.answer(ok=True)
    except Exception:
        await pre_checkout_query.answer(ok=False, error_message="Ошибка проверки счёта.")


@router.message(F.successful_payment)
async def handle_successful_payment(message: Message) -> None:
    sp = message.successful_payment
    if not sp or not message.from_user:
        return
    try:
        data = json.loads(sp.invoice_payload or "{}")
    except Exception:
        data = {}

    plan_id = data.get("plan_id", "month_30")
    plan = TARIFFS.get(plan_id, TARIFFS["month_30"])
    expires_at = grant_subscription(
        user_id=message.from_user.id,
        plan_id=plan["id"],
        charge_id=sp.telegram_payment_charge_id,
    )
    exp_str = expires_at.strftime("%d.%m.%Y %H:%M UTC")

    await message.answer(
        f"✅ <b>Оплата прошла успешно!</b>\n"
        f"Тариф: <b>{plan['title']}</b>\n"
        f"Списано: <b>{sp.total_amount} ⭐</b>\n"
        f"Доступ активен до: <b>{exp_str}</b>",
        parse_mode="HTML",
    )

    if ADMIN_TG_ID:
        await bot.send_message(
            ADMIN_TG_ID,
            f"💰 Оплата Stars: user_id={message.from_user.id}, тариф={plan['title']}, "
            f"сумма={sp.total_amount} ⭐, до {exp_str}",
        )


# --- Единый FastAPI app (без start_polling) ---
app = FastAPI(title="SamStroy API + Telegram Bot")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await bot.session.close()


@app.get("/", response_class=HTMLResponse)
@app.head("/")
async def root() -> HTMLResponse:
    return HTMLResponse(
        f"<html><body><h3>SamStroy API работает</h3>"
        f"<p><a href='{WEBAPP_URL}'>Открыть Mini App</a></p></body></html>"
    )


@app.get("/health")
async def health() -> dict:
    return {"ok": True}


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request) -> JSONResponse:
    if WEBHOOK_SECRET:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if header_secret != WEBHOOK_SECRET:
            raise HTTPException(status_code=403, detail="Invalid secret token")

    payload = await request.json()
    update = Update.model_validate(payload)
    await dp.feed_update(bot, update)
    return JSONResponse({"ok": True})


class CreateInvoiceRequest(BaseModel):
    plan_id: str
    owner_slug: str = "demo"
    tg_user_id: Optional[int] = None


class RequestPlanRequest(BaseModel):
    plan_id: str
    payment_method: str = "stars"  # "stars" | "bot_invoice" | "manager_transfer"
    owner_slug: str = "demo"
    tg_user_id: Optional[int] = None
    client_name: Optional[str] = None
    client_phone: Optional[str] = None


@app.get("/api/config")
async def api_config(owner: str = "demo") -> dict:
    slug = (owner or "demo").strip().lower()
    return OWNER_CONFIGS.get(slug, OWNER_CONFIGS["demo"])


@app.post("/api/lead")
async def api_lead(
    request: Request,
    owner_slug: Optional[str] = Form(default=None),
    client_name: Optional[str] = Form(default=None),
    client_phone: Optional[str] = Form(default=None),
    tg_user_id: Optional[str] = Form(default=None),
    calc_summary: Optional[str] = Form(default=None),
    total_price: Optional[str] = Form(default=None),
    plan_png: Optional[UploadFile] = File(default=None),
) -> dict:
    png_bytes: Optional[bytes] = None
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        body = await request.json()
        owner_slug = str(body.get("owner_slug") or "demo")
        client_name = str(body.get("client_name") or "")
        client_phone = str(body.get("client_phone") or "")
        tg_user_id = str(body.get("tg_user_id") or "")
        calc_summary = str(body.get("calc_summary") or "")
        total_price = str(body.get("total_price") or "0")
    else:
        owner_slug = owner_slug or "demo"
        client_name = client_name or ""
        client_phone = client_phone or ""
        tg_user_id = tg_user_id or ""
        calc_summary = calc_summary or ""
        total_price = total_price or "0"
        if plan_png is not None:
            png_bytes = await plan_png.read()

    lead_record = {
        "owner_slug": owner_slug,
        "client_name": client_name,
        "client_phone": client_phone,
        "tg_user_id": tg_user_id,
        "total_price": total_price,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    LEADS_STORE.append(lead_record)

    text_msg = (
        f"📩 <b>Новая заявка ({owner_slug})</b>\n"
        f"Имя: <b>{client_name or '-'}</b>\n"
        f"Контакт: <code>{client_phone or '-'}</code>\n"
        f"TG ID: <code>{tg_user_id or '-'}</code>\n"
        f"Итого: <b>{total_price}</b>\n\n"
        f"<pre>{(calc_summary or '')[:3200]}</pre>"
    )

    if ADMIN_TG_ID:
        try:
            if png_bytes:
                photo = BufferedInputFile(png_bytes, filename="chertezh-doma.png")
                await bot.send_photo(
                    ADMIN_TG_ID,
                    photo=photo,
                    caption=f"📐 Чертёж и заявка от {client_name or 'клиента'} ({client_phone or '-'}) • Итого: {total_price}",
                )
            await bot.send_message(ADMIN_TG_ID, text_msg, parse_mode="HTML")
        except Exception:
            pass

    return {"ok": True, "lead_id": len(LEADS_STORE)}


@app.post("/api/billing/create-invoice")
async def api_create_invoice(req: CreateInvoiceRequest) -> dict:
    plan = TARIFFS.get(req.plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Tariff not found")

    payload = json.dumps({"plan_id": plan["id"], "owner": req.owner_slug}, separators=(",", ":"))
    prices = [LabeledPrice(label=plan["title"][:32], amount=plan["stars"])]
    invoice_url = await bot.create_invoice_link(
        title=plan["title"][:32],
        description=plan["description"][:255],
        payload=payload[:128],
        provider_token="",
        currency="XTR",
        prices=prices,
    )
    return {"invoice_url": invoice_url, "plan": plan}


@app.post("/api/billing/request-plan")
async def api_request_plan(req: RequestPlanRequest) -> dict:
    plan = TARIFFS.get(req.plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Tariff not found")

    if req.tg_user_id and req.payment_method in ("stars", "bot_invoice"):
        try:
            await send_stars_invoice_to_chat(req.tg_user_id, plan["id"], req.owner_slug)
        except Exception:
            pass

    if ADMIN_TG_ID:
        await bot.send_message(
            ADMIN_TG_ID,
            f"📩 Заявка на тариф: <b>{plan['title']}</b>\n"
            f"Способ: <code>{req.payment_method}</code>\n"
            f"TG ID: <code>{req.tg_user_id or '-'}</code>\n"
            f"Клиент: {req.client_name or '-'} ({req.client_phone or '-'})",
            parse_mode="HTML",
        )
    return {"ok": True, "plan": plan}


@app.get("/api/billing/status/{tg_user_id}")
async def api_billing_status(tg_user_id: int) -> dict:
    sub = SUBSCRIPTIONS_STORE.get(tg_user_id)
    if not sub:
        return {"active": False, "subscription": None}
    exp_dt = datetime.fromisoformat(sub["expires_at"])
    is_active = exp_dt > datetime.now(timezone.utc)
    return {"active": is_active, "subscription": sub}
