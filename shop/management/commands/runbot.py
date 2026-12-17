"""Telegram botni ishga tushirish: python manage.py runbot"""
import asyncio
import html
import io
import json
import logging
import os
import threading
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command as Cmd, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.db.models import Avg, Q, Sum
from django.utils import timezone

from shop.models import (
    BillingPayment,
    BotProfile,
    BotState,
    Category,
    Order,
    PlatformSettings,
    Service,
    Shop,
    parse_code,
)
from shop.payutil import CURRENCY, amount_ok, parse_narx_args, payload_for, payload_id, to_tiyin
from shop.telegram import (
    admin_keyboard,
    build_daily_report_text,
    money,
    notify_admins_new,
    notify_owners_billing,
    notify_shop_text,
    order_text,
    run_subscription_checks,
    send_daily_reports,
)

log = logging.getLogger(__name__)
router = Router()
SKIP_TEXT = "⏭ O'tkazib yuborish"
BACK_TEXT = "⬅️ Orqaga"
PAGE_SIZE = 5


async def safe_edit_text(msg: Message, text: str, reply_markup=None):
    """Bir xil matnga bosilganda TelegramBadRequest (message is not modified) xatosini yutadi."""
    try:
        return await msg.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        raise


class DjangoDBStorage(BaseStorage):
    """FSM holatlarini SQLite/Django bazasida saqlaydi."""

    @staticmethod
    def _make_key(key: StorageKey) -> str:
        return f"{key.bot_id}:{key.chat_id}:{key.user_id}:{key.destiny}"

    async def set_state(self, key: StorageKey, state=None) -> None:
        k = self._make_key(key)
        st = state.state if isinstance(state, State) else state
        await BotState.objects.aupdate_or_create(key=k, defaults={"state": st})

    async def get_state(self, key: StorageKey):
        obj = await BotState.objects.filter(key=self._make_key(key)).afirst()
        return obj.state if obj else None

    async def set_data(self, key: StorageKey, data: dict) -> None:
        k = self._make_key(key)
        await BotState.objects.aupdate_or_create(key=k, defaults={"data": json.dumps(data or {})})

    async def get_data(self, key: StorageKey) -> dict:
        obj = await BotState.objects.filter(key=self._make_key(key)).afirst()
        if not obj or not obj.data:
            return {}
        try:
            return json.loads(obj.data)
        except Exception:
            return {}

    async def close(self) -> None:
        pass


def is_owner(uid: int) -> bool:
    return uid in settings.OWNER_IDS


async def managed_shops(uid: int):
    shops = [s async for s in Shop.objects.all()]
    if is_owner(uid):
        return shops
    return [s for s in shops if uid in s.admin_id_list]


def can_manage_order(uid: int, o: Order) -> bool:
    if is_owner(uid):
        return True
    if o.shop:
        return uid in o.shop.admin_id_list
    return uid in settings.ADMIN_IDS


def akb(o: Order):
    return InlineKeyboardMarkup.model_validate(admin_keyboard(o))


def site_kb(shop: Shop = None):
    kb = InlineKeyboardBuilder()
    kb.button(text="📍 Lokatsiya", callback_data=f"loc:{shop.id if shop else 0}")
    if settings.SITE_URL.startswith("https://"):
        url = f"{settings.SITE_URL}/s/{shop.slug}/" if shop else settings.SITE_URL
        kb.button(text="🌐 Saytga kirish", url=url)
        kb.button(text="❓ Qo'llanma", callback_data="guide:menu")
        kb.adjust(2, 1)
    else:
        kb.button(text="❓ Qo'llanma", callback_data="guide:menu")
        kb.adjust(2)
    return kb.as_markup()


async def main_kb(uid: int = 0):
    rows = [
        ["🛠 Buyurtma berish", "📦 Buyurtmalarim"],
        ["💰 Narxlar", "🏪 Ustaxonalar"],
        ["ℹ️ Aloqa", "❓ Qo'llanma"],
    ]
    kb = [[KeyboardButton(text=t) for t in r] for r in rows]
    https = settings.SITE_URL.startswith("https://")
    if https:
        kb.append([
            KeyboardButton(text="📍 Lokatsiya"),
            KeyboardButton(text="🌐 Platforma (Sayt)", web_app=WebAppInfo(url=settings.SITE_URL)),
        ])
    else:
        kb.append([KeyboardButton(text="📍 Lokatsiya")])
    m_shops = await managed_shops(uid)
    if m_shops:
        kb.append([KeyboardButton(text="🆕 Yangi buyurtmalar"), KeyboardButton(text="📋 Faol buyurtmalar")])
        kb.append([KeyboardButton(text="⚙️ Narx tahrirlash"), KeyboardButton(text="💳 Obunam")])
        if https:
            panel_url = f"{settings.SITE_URL}/s/{m_shops[0].slug}/panel/"
            kb.append([KeyboardButton(text="🖥 Ustaxona paneli", web_app=WebAppInfo(url=panel_url))])
    if is_owner(uid):
        kb.append([KeyboardButton(text="👑 Platforma egasi")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


async def get_active_shops():
    now = timezone.now()
    return [
        s async for s in Shop.objects.filter(sub_status__in=["trial", "active"], expires_at__gt=now).order_by("id")
    ]


async def get_user_shop(uid: int):
    prof = await BotProfile.objects.select_related("last_shop").filter(tg_user_id=uid).afirst()
    if prof and prof.last_shop and prof.last_shop.is_active:
        return prof.last_shop
    active = await get_active_shops()
    return active[0] if len(active) == 1 else None


class Flow(StatesGroup):
    shop = State()
    device = State()
    problem = State()
    model = State()
    notes = State()
    photo = State()
    phone = State()
    method = State()
    address = State()
    location = State()
    confirm = State()


class AdminFlow(StatesGroup):
    price = State()
    parts = State()
    msg = State()
    done_photo = State()
    svc_price = State()
    shop_loc = State()


class CustomerFlow(StatesGroup):
    reply = State()
    review_text = State()


class BillingFlow(StatesGroup):
    receipt = State()


# ---------------------------------------------------------------- umumiy
@router.message(CommandStart())
async def start(m: Message, state: FSMContext, command: CommandObject):
    await state.clear()
    args = (command.args or "").strip()

    if args.startswith("shop_"):
        slug = args[5:].strip()
        shop = await Shop.objects.filter(slug=slug).afirst()
        if shop and shop.is_active:
            await BotProfile.objects.aupdate_or_create(
                tg_user_id=m.from_user.id, defaults={"last_shop": shop}
            )
            await m.answer(
                f"Assalomu alaykum! 🔧 <b>{html.escape(shop.name)}</b> ga xush kelibsiz.\n"
                f"{html.escape(shop.tagline)}\n📞 {html.escape(shop.phone)}",
                reply_markup=site_kb(shop),
            )
            return await m.answer("Buyurtma berish uchun «🛠 Buyurtma berish» tugmasini bosing 👇",
                                  reply_markup=await main_kb(m.from_user.id))
        if shop and not shop.is_active:
            await m.answer(f"⛔ <b>{html.escape(shop.name)}</b> hozircha vaqtincha faol emas.")
            return await m.answer("Boshqa ustaxonalarni ko'rishingiz mumkin 👇",
                                  reply_markup=await main_kb(m.from_user.id))

    pk = parse_code(args) if args else None
    if pk:
        o = await Order.objects.select_related("shop").filter(pk=pk, tg_user_id__isnull=True).afirst()
        if o:
            o.tg_user_id = m.from_user.id
            o.tg_username = m.from_user.username or ""
            o.tg_name = m.from_user.full_name
            await o.asave(update_fields=["tg_user_id", "tg_username", "tg_name"])
            if o.shop:
                await BotProfile.objects.aupdate_or_create(
                    tg_user_id=m.from_user.id, defaults={"last_shop": o.shop}
                )
            await sync_to_async(notify_shop_text)(o.shop, f"🔗 Mijoz Telegramni uladi\n\n{order_text(o)}")
            await m.answer(f"✅ {o.code} buyurtmasi ulandi. Holati o'zgarganda shu yerda xabar olasiz.")

    ps = await sync_to_async(PlatformSettings.get_solo)()
    await m.answer(
        f"Assalomu alaykum! 🔧 <b>{html.escape(ps.brand_name)}</b> botiga xush kelibsiz.\n"
        "Telefon, kompyuter, kalonka va boshqa texnikani ishonchli ustaxonalarda tuzating.",
        reply_markup=site_kb(),
    )
    await m.answer("Bosh menyu 👇", reply_markup=await main_kb(m.from_user.id))


@router.message(Cmd("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=await main_kb(m.from_user.id))


@router.message(Cmd("sayt"))
async def site(m: Message):
    shop = await get_user_shop(m.from_user.id)
    kb = site_kb(shop)
    await m.answer("Saytimiz 👇" if kb else "Sayt manzili hali sozlanmagan.", reply_markup=kb)


@router.message(Cmd("myid"))
async def myid(m: Message):
    await m.answer(f"Sizning Telegram ID: <code>{m.from_user.id}</code>")


def guide_menu_kb(is_adm: bool = False, is_own: bool = False):
    kb = InlineKeyboardBuilder()
    kb.button(text="🚀 Boshlash (/start) va buyurtma", callback_data="guide:start")
    kb.button(text="📦 Kuzatish va baho berish", callback_data="guide:track")
    kb.button(text="💳 Obuna va oylik to'lov", callback_data="guide:obuna")
    kb.button(text="🔧 Usta / Admin qo'llanmasi", callback_data="guide:admin")
    if is_own:
        kb.button(text="👑 Platforma egasi (/owner)", callback_data="guide:owner")
    kb.adjust(1)
    return kb.as_markup()


def guide_back_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Qo'llanma bo'limlari", callback_data="guide:menu")
    return kb.as_markup()


GUIDE_SECTIONS = {
    "start": (
        "🚀 <b>Boshlash (/start) va buyurtma berish</b>\n\n"
        "1️⃣ Botni ishga tushirish uchun <code>/start</code> bosing.\n"
        "2️⃣ <b>🛠 Buyurtma berish</b> tugmasini bosing.\n"
        "3️⃣ Ustaxona → Qurilma turi → Muammoni tanlang.\n"
        "4️⃣ Qurilma modeli va (xohlasangiz) rasmini yuboring.\n"
        "5️⃣ <b>📲 Raqamimni yuborish</b> tugmasini 1 marta bosing.\n"
        "6️⃣ Kuryer kerakmi yoki o'zingiz olib kelasizmi — tanlang va <b>✅ Tasdiqlash</b> bosing!\n\n"
        "• Adashib ketsangiz: istalgan payt <code>/cancel</code> yozing.\n"
        "• Ustaxonani almashtirish uchun: <b>🏪 Ustaxonalar</b>."
    ),
    "track": (
        "📦 <b>Buyurtmani kuzatish va tasdiqlash</b>\n\n"
        "• <b>📦 Buyurtmalarim</b> tugmasini bossangiz oxirgi buyurtmalaringiz chiqadi.\n"
        "• Usta diagnostika qilib narx yozganda sizga <b>✅ Roziman, ta'mirlang</b> / <b>❌ Bekor qilish</b> tugmalari keladi.\n"
        "• Ta'mir bitgach kafolat muddati va ⭐ baholash tugmalari chiqadi.\n"
        "• Usta savol yozsa, tagidagi <b>↩️ Javob yozish</b> tugmasi orqali javob bering."
    ),
    "obuna": (
        "💳 <b>Obuna va oylik to'lov (Ustaxonalar uchun)</b>\n\n"
        "1️⃣ Pastki menyuda <b>💳 Obunam</b> tugmasini bosing (yoki <code>/obuna</code>).\n"
        "2️⃣ Necha kun qolgani, tugash sanasi va karta raqami chiqadi.\n"
        "3️⃣ Oylik to'lovni kartaga o'tkazing.\n"
        "4️⃣ <b>🧾 Chek yuborish (1 oy)</b> tugmasini bosib, chek rasmini (skrinshot) shu botga tashlang.\n"
        "5️⃣ Platforma egasi tasdiqlashi bilan obunangiz avtomatik +30 kunga uzayadi!\n\n"
        "• Eslatma: muddat tugashidan 5, 3 va 1 kun oldin bot o'zi ogohlantiradi."
    ),
    "admin": (
        "🔧 <b>Ustaxona admini (Usta) qo'llanmasi</b>\n\n"
        "• <b>🆕 Yangi buyurtmalar</b> / <b>📋 Faol buyurtmalar</b> — buyurtmalarni ko'rish.\n"
        "• Buyurtma ostidagi tugmalar:\n"
        "  — <b>✅ Qabul qilish</b> → <b>🔍 Diagnostika</b> → <b>💬 Tasdiqqa yuborish</b>\n"
        "  — <b>💵 Narx qo'yish</b> (<code>/narx UST-1001 350000</code>)\n"
        "  — <b>🔩 Qism xarajati</b> (sof foyda avtomatik hisoblanadi)\n"
        "  — <b>📷 Tayyor rasm</b> (tuzatilgan qurilma rasmini mijozga yuborish)\n"
        "  — <b>💵 To'landi</b> → <b>🏁 Topshirildi</b>\n"
        "• <b>⚙️ Narx tahrirlash</b> (<code>/narxlar</code>) — ta'mir narxlarini o'zgartirish.\n"
        "• <b>/hisobot</b> — bugungi hisobot (21:00 da avtomatik ham keladi).\n"
        "• <b>/qidir UST-1001</b> — kod yoki telefon bilan qidirish."
    ),
    "owner": (
        "👑 <b>Platforma egasi qo'llanmasi</b>\n\n"
        "• <b>👑 Platforma egasi</b> (<code>/owner</code>) — barcha ustaxonalar, tushum, +30 kun uzaytirish va bloklash.\n"
        "• Chek kelganda rasm ostida <b>✅ Tasdiqlash</b> / <b>❌ Rad etish</b> tugmalari chiqadi.\n"
        "• <b>/backup</b> — baza nusxasini (<code>db.sqlite3</code>) yuklab olish."
    ),
}


@router.message(Cmd("help"))
@router.message(F.text == "❓ Qo'llanma")
async def help_guide(m: Message):
    m_shops = await managed_shops(m.from_user.id)
    await m.answer(
        "📖 <b>Qo'llanma</b>\nKerakli bo'lim tugmasini bosing 👇",
        reply_markup=guide_menu_kb(is_adm=bool(m_shops), is_own=is_owner(m.from_user.id)),
    )


@router.callback_query(F.data.startswith("guide:"))
async def cb_guide(c: CallbackQuery):
    sec = c.data.split(":")[1]
    if sec == "menu":
        await c.answer()
        m_shops = await managed_shops(c.from_user.id)
        return await safe_edit_text(
            c.message,
            "📖 <b>Qo'llanma</b>\nKerakli bo'lim tugmasini bosing 👇",
            reply_markup=guide_menu_kb(is_adm=bool(m_shops), is_own=is_owner(c.from_user.id)),
        )
    txt = GUIDE_SECTIONS.get(sec)
    if not txt:
        return await c.answer("Bo'lim topilmadi")
    await c.answer()
    await safe_edit_text(c.message, txt, reply_markup=guide_back_kb())


@router.message(F.text == "ℹ️ Aloqa")
async def contact(m: Message):
    shop = await get_user_shop(m.from_user.id)
    if shop:
        txt = (
            f"🏪 <b>{html.escape(shop.name)}</b>\n"
            f"📞 {html.escape(shop.phone)}\n"
            f"🕘 {html.escape(shop.work_hours)}\n"
            f"📍 {html.escape(shop.address or 'Ko‘rsatilmagan')}"
        )
        return await m.answer(txt)
    ps = await sync_to_async(PlatformSettings.get_solo)()
    await m.answer(
        f"🏢 <b>{html.escape(ps.brand_name)}</b>\n"
        f"📞 {html.escape(ps.support_phone or '+998 91 655 14 09')}\n"
        f"✈️ {html.escape(ps.support_tg or 'Admin')}"
    )


async def send_shop_location(target: Message, shop: Shop, uid: int = 0):
    if shop.latitude is not None and shop.longitude is not None:
        await target.answer_location(latitude=shop.latitude, longitude=shop.longitude)
    kb = InlineKeyboardBuilder()
    map_link = shop.effective_map_url
    if map_link:
        kb.button(text="🗺 Xaritada ochish", url=map_link)
    is_adm = bool(uid) and (is_owner(uid) or uid in shop.admin_id_list)
    if is_adm:
        kb.button(text="📌 Turgan joyimni saqlash", callback_data=f"setloc:{shop.id}")
    kb.adjust(1)
    hint = ""
    if is_adm and shop.latitude is None:
        hint = "\n\nℹ️ Aniq nuqta hali o'rnatilmagan — ustaxonada turib «📌 Turgan joyimni saqlash» ni bosing."
    await target.answer(
        f"📍 <b>{html.escape(shop.name)}</b>\n"
        f"Manzil: {html.escape(shop.address or 'Ko‘rsatilmagan')}\n"
        f"🕘 {html.escape(shop.work_hours)}\n"
        f"📞 {html.escape(shop.phone)}{hint}",
        reply_markup=kb.as_markup() if kb.buttons else None,
    )


@router.message(Cmd("lokatsiya"))
@router.message(F.text == "📍 Lokatsiya")
async def location_cmd(m: Message):
    shop = await get_user_shop(m.from_user.id)
    if shop:
        return await send_shop_location(m, shop, m.from_user.id)
    shops = await get_active_shops()
    if not shops:
        return await m.answer("Hozircha faol ustaxonalar yo'q.")
    kb = InlineKeyboardBuilder()
    for s in shops:
        kb.button(text=f"📍 {s.name}", callback_data=f"loc:{s.id}")
    kb.adjust(1)
    await m.answer("Qaysi ustaxona manzilini ko'rasiz?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("loc:"))
async def cb_location(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    if sid:
        shop = await Shop.objects.filter(pk=sid).afirst()
        if not shop:
            return await c.answer("Topilmadi", show_alert=True)
        await c.answer()
        return await send_shop_location(c.message, shop, c.from_user.id)
    shop = await get_user_shop(c.from_user.id)
    if shop:
        await c.answer()
        return await send_shop_location(c.message, shop, c.from_user.id)
    shops = await get_active_shops()
    if not shops:
        return await c.answer("Faol ustaxona yo'q", show_alert=True)
    kb = InlineKeyboardBuilder()
    for s in shops:
        kb.button(text=f"📍 {s.name}", callback_data=f"loc:{s.id}")
    kb.adjust(1)
    await c.message.answer("Qaysi ustaxona manzilini ko'rasiz?", reply_markup=kb.as_markup())
    await c.answer()


async def ask_shop_pin(target: Message, state: FSMContext, shop: Shop):
    await state.set_state(AdminFlow.shop_loc)
    await state.update_data(loc_shop_id=shop.id)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📍 Turgan joyimni yuborish", request_location=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await target.answer(
        f"📌 <b>{html.escape(shop.name)}</b> uchun aniq lokatsiyani saqlash:\n"
        "Telefoningizda GPS ni yoqib, pastdagi «📍 Turgan joyimni yuborish» tugmasini bosing (yoki /cancel):",
        reply_markup=kb,
    )


@router.message(Cmd("setloc"))
async def cmd_setloc(m: Message, state: FSMContext):
    shops = await managed_shops(m.from_user.id)
    if not shops:
        return
    if len(shops) == 1:
        return await ask_shop_pin(m, state, shops[0])
    kb = InlineKeyboardBuilder()
    for s in shops[:20]:
        kb.button(text=f"📌 {s.name}", callback_data=f"setloc:{s.id}")
    kb.adjust(1)
    await m.answer("Qaysi ustaxonaning lokatsiyasini yangilaysiz?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("setloc:"))
async def cb_setloc(c: CallbackQuery, state: FSMContext):
    sid = int(c.data.split(":")[1])
    s = await Shop.objects.filter(pk=sid).afirst()
    if not s or not (is_owner(c.from_user.id) or c.from_user.id in s.admin_id_list):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer()
    await ask_shop_pin(c.message, state, s)


@router.message(AdminFlow.shop_loc, F.location)
async def save_shop_pin(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    s = await Shop.objects.filter(pk=d.get("loc_shop_id")).afirst()
    if not s:
        return await m.answer("Ustaxona topilmadi.", reply_markup=await main_kb(m.from_user.id))
    s.latitude = round(m.location.latitude, 6)
    s.longitude = round(m.location.longitude, 6)
    await s.asave(update_fields=["latitude", "longitude"])
    await m.answer(
        f"✅ <b>{html.escape(s.name)}</b> ning aniq xarita nuqtasi saqlandi!\n"
        "Endi mijozlar «📍 Lokatsiya» tugmasini bossa, xaritada aynan shu joy ko'rinadi.",
        reply_markup=await main_kb(m.from_user.id),
    )


@router.message(AdminFlow.shop_loc)
async def shop_pin_reminder(m: Message):
    await m.answer("Pastdagi «📍 Turgan joyimni yuborish» tugmasini bosing (yoki /cancel yozing).")


@router.message(F.text == "🏪 Ustaxonalar")
async def list_shops(m: Message):
    shops = await get_active_shops()
    if not shops:
        return await m.answer("Hozircha faol ustaxonalar yo'q.")
    kb = InlineKeyboardBuilder()
    for s in shops:
        kb.button(text=f"🏪 {s.name}", callback_data=f"setshop:{s.id}")
    kb.adjust(1)
    await m.answer("Ustaxonani tanlang:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("setshop:"))
async def cb_set_shop(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    shop = await Shop.objects.filter(pk=sid).afirst()
    if not shop or not shop.is_active:
        return await c.answer("Bu ustaxona faol emas.", show_alert=True)
    await BotProfile.objects.aupdate_or_create(tg_user_id=c.from_user.id, defaults={"last_shop": shop})
    await c.message.edit_text(
        f"✅ Tanlangan ustaxona: <b>{html.escape(shop.name)}</b>\n"
        f"📞 {html.escape(shop.phone)}\n📍 {html.escape(shop.address or '—')}"
    )
    await c.answer("Tanlandi")


@router.message(F.text == "💰 Narxlar")
async def prices(m: Message):
    shop = await get_user_shop(m.from_user.id)
    if not shop:
        shops = await get_active_shops()
        if not shops:
            return await m.answer("Hozircha faol ustaxonalar yo'q.")
        kb = InlineKeyboardBuilder()
        for s in shops:
            kb.button(text=f"💰 {s.name}", callback_data=f"prshop:{s.id}")
        kb.adjust(1)
        return await m.answer("Qaysi ustaxona narxlarini ko'rasiz?", reply_markup=kb.as_markup())
    await send_shop_prices(m, shop)


@router.callback_query(F.data.startswith("prshop:"))
async def cb_prices_shop(c: CallbackQuery):
    shop = await Shop.objects.filter(pk=int(c.data.split(":")[1])).afirst()
    if not shop:
        return await c.answer("Topilmadi", show_alert=True)
    await c.answer()
    await send_shop_prices(c.message, shop)


async def send_shop_prices(m: Message, shop: Shop):
    out, last = [f"<b>{html.escape(shop.name)} — Taxminiy narxlar</b>\n(Aniq narx diagnostikadan keyin)"], None
    async for s in Service.objects.select_related("category").filter(category__shop=shop, price_max__gt=0):
        if s.category_id != last:
            out.append(f"\n<b>{s.category.icon} {html.escape(s.category.name)}</b>")
            last = s.category_id
        out.append(f"• {html.escape(s.name)}: {money(s.price_min)} – {money(s.price_max)}")
    out.append(f"\n🚚 Kuryer: {money(shop.delivery_fee)}")
    await m.answer("\n".join(out))


@router.message(F.text == "📦 Buyurtmalarim")
async def my_orders(m: Message):
    rows = [o async for o in Order.objects.select_related("shop").filter(tg_user_id=m.from_user.id)[:5]]
    if not rows:
        return await m.answer("Sizda hali buyurtma yo'q.")
    for o in rows:
        await m.answer(order_text(o), reply_markup=customer_order_kb(o))


def customer_order_kb(o: Order):
    kb = InlineKeyboardBuilder()
    if o.status == "wait_approve" and o.final_price:
        kb.button(text="✅ Roziman, ta'mirlang", callback_data=f"approve:{o.id}:1")
        kb.button(text="❌ Bekor qilish", callback_data=f"approve:{o.id}:0")
    if settings.PAYMENT_TOKEN and o.final_price and not o.paid and o.status != "cancelled":
        kb.button(text=f"💳 To'lash ({money(o.final_price)})", callback_data=f"pay:{o.id}")
    kb.adjust(2)
    return kb.as_markup() if kb.buttons else None


# ---------------------------------------------------------------- buyurtma oqimi
@router.message(F.text == "🛠 Buyurtma berish")
async def new_order(m: Message, state: FSMContext):
    await state.clear()
    active = await get_active_shops()
    if not active:
        return await m.answer("Hozircha faol ustaxonalar mavjud emas.")
    prof = await BotProfile.objects.select_related("last_shop").filter(tg_user_id=m.from_user.id).afirst()
    if len(active) == 1:
        return await start_shop_order(m, state, active[0])
    kb = InlineKeyboardBuilder()
    if prof and prof.last_shop and prof.last_shop.is_active:
        kb.button(text=f"⭐ {prof.last_shop.name} (oxirgi)", callback_data=f"osh:{prof.last_shop.id}")
    for s in active:
        if not (prof and prof.last_shop_id == s.id):
            kb.button(text=f"🏪 {s.name}", callback_data=f"osh:{s.id}")
    kb.adjust(1)
    await state.set_state(Flow.shop)
    await m.answer("Qaysi ustaxonaga buyurtma berasiz?\n(Bekor qilish: /cancel)", reply_markup=kb.as_markup())


@router.callback_query(Flow.shop, F.data.startswith("osh:"))
async def pick_shop(c: CallbackQuery, state: FSMContext):
    shop = await Shop.objects.filter(pk=int(c.data[4:])).afirst()
    if not shop or not shop.is_active:
        return await c.answer("Ustaxona hozircha faol emas.", show_alert=True)
    await c.answer()
    await BotProfile.objects.aupdate_or_create(tg_user_id=c.from_user.id, defaults={"last_shop": shop})
    await start_shop_order(c.message, state, shop, edit=True)


async def start_shop_order(m: Message, state: FSMContext, shop: Shop, edit=False):
    await state.update_data(shop_id=shop.id)
    kb = InlineKeyboardBuilder()
    seen_cats = set()
    async for cat in Category.objects.filter(shop=shop):
        key = cat.name.strip().lower()
        if key in seen_cats:
            continue
        seen_cats.add(key)
        kb.button(text=f"{cat.icon} {cat.name}", callback_data=f"dev:{cat.id}")
    kb.adjust(1)
    if not kb.buttons:
        await state.clear()
        return await m.answer("Bu ustaxonada hali xizmatlar qo'shilmagan.")
    await state.set_state(Flow.device)
    txt = f"🏪 <b>{html.escape(shop.name)}</b>\nQaysi qurilmani ta'mirlatmoqchisiz?\n(Bekor qilish: /cancel)"
    if edit:
        await safe_edit_text(m, txt, reply_markup=kb.as_markup())
    else:
        await m.answer(txt, reply_markup=kb.as_markup())


@router.callback_query(Flow.device, F.data.startswith("dev:"))
async def pick_device(c: CallbackQuery, state: FSMContext):
    cid = int(c.data[4:])
    cat = await Category.objects.filter(pk=cid).afirst()
    services = [s async for s in Service.objects.filter(category_id=cid)]
    if not cat or not services:
        return await c.answer("Bu bo'limda xizmat topilmadi.", show_alert=True)
    await c.answer()
    if len(services) == 1 and "boshqa" in services[0].name.lower():
        s = services[0]
        await state.update_data(sid=s.id)
        await state.set_state(Flow.model)
        await safe_edit_text(c.message, f"{cat.icon} {cat.name}")
        kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BACK_TEXT)]], resize_keyboard=True)
        await c.message.answer(
            "Qurilma nomi va modelini yozing (masalan: Planshet iPad, Smart soat):",
            reply_markup=kb,
        )
        return
    kb = InlineKeyboardBuilder()
    for s in services:
        kb.button(text=s.name, callback_data=f"prob:{s.id}")
    kb.button(text=BACK_TEXT, callback_data="back:device")
    kb.adjust(1)
    await state.set_state(Flow.problem)
    await safe_edit_text(c.message, "Muammo nima?", reply_markup=kb.as_markup())


@router.callback_query(Flow.problem, F.data == "back:device")
async def back_to_device(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    shop = await Shop.objects.filter(pk=d.get("shop_id")).afirst()
    if not shop:
        await state.clear()
        return await c.answer("Qayta boshlang: /start")
    await c.answer()
    await start_shop_order(c.message, state, shop, edit=True)


@router.callback_query(Flow.problem, F.data.startswith("prob:"))
async def pick_problem(c: CallbackQuery, state: FSMContext):
    s = await Service.objects.select_related("category").filter(pk=int(c.data[5:])).afirst()
    if not s:
        return await c.answer("Bu xizmat topilmadi, boshqasini tanlang.", show_alert=True)
    await c.answer()
    await state.update_data(sid=s.id)
    await state.set_state(Flow.model)
    await safe_edit_text(c.message, f"{s.category.icon} {s.category.name}: {s.name}")
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BACK_TEXT)]], resize_keyboard=True)
    await c.message.answer("Qurilma modelini yozing (masalan: Samsung A54):", reply_markup=kb)


@router.message(Flow.model, F.text == BACK_TEXT)
async def back_from_model(m: Message, state: FSMContext):
    d = await state.get_data()
    shop = await Shop.objects.filter(pk=d.get("shop_id")).afirst()
    await m.answer("Qurilma tanlashga qaytamiz.", reply_markup=ReplyKeyboardRemove())
    if shop:
        await start_shop_order(m, state, shop)


@router.message(Flow.model, F.text)
async def get_model(m: Message, state: FSMContext):
    await state.update_data(model=m.text.strip()[:80])
    d = await state.get_data()
    s = await Service.objects.filter(pk=d.get("sid")).afirst()
    is_other = s and "boshqa" in s.name.lower()
    rows = []
    if not is_other:
        rows.append([KeyboardButton(text=SKIP_TEXT)])
    rows.append([KeyboardButton(text=BACK_TEXT)])
    kb = ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)
    await state.set_state(Flow.notes)
    prompt = "Muammo haqida batafsil yozing:" if is_other else "Muammo haqida qo'shimcha izoh yozing (ixtiyoriy):"
    await m.answer(prompt, reply_markup=kb)


@router.message(Flow.notes, F.text == BACK_TEXT)
async def back_from_notes(m: Message, state: FSMContext):
    await state.set_state(Flow.model)
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BACK_TEXT)]], resize_keyboard=True)
    await m.answer("Qurilma modelini yozing:", reply_markup=kb)


@router.message(Flow.notes, F.text)
async def get_notes(m: Message, state: FSMContext):
    txt = "" if m.text == SKIP_TEXT else m.text.strip()[:500]
    await state.update_data(notes=txt)
    await ask_photo(m, state)


async def ask_photo(m: Message, state: FSMContext):
    kb = InlineKeyboardBuilder()
    kb.button(text=SKIP_TEXT, callback_data="skip:photo")
    await state.set_state(Flow.photo)
    await m.answer("📝 Saqlandi.", reply_markup=ReplyKeyboardRemove())
    await m.answer(
        "📷 Qurilmaning rasmini yuboring (ustaga muammoni ko'rish oson bo'ladi).\nXohlamasangiz, o'tkazib yuboring.",
        reply_markup=kb.as_markup(),
    )


@router.message(Flow.photo, F.photo)
async def get_photo(m: Message, state: FSMContext):
    await state.update_data(photo_id=m.photo[-1].file_id)
    await m.answer("✅ Rasm qabul qilindi.")
    await ask_phone(m, state, m.from_user.id)


@router.callback_query(Flow.photo, F.data == "skip:photo")
async def skip_photo(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📷 Rasm: o'tkazib yuborildi")
    await c.answer()
    await ask_phone(c.message, state, c.from_user.id)


@router.message(Flow.photo)
async def photo_reminder(m: Message):
    await m.answer("Iltimos, rasm yuboring yoki yuqoridagi «O'tkazib yuborish» tugmasini bosing.")


async def ask_phone(m: Message, state: FSMContext, uid: int):
    prof = await BotProfile.objects.filter(tg_user_id=uid).afirst()
    rows = [[KeyboardButton(text="📲 Raqamimni yuborish", request_contact=True)]]
    if prof and prof.phone:
        rows.append([KeyboardButton(text=prof.phone)])
    kb = ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=True)
    await state.set_state(Flow.phone)
    await m.answer("Telefon raqamingizni yuboring yoki yozing (+998...):", reply_markup=kb)


@router.message(Flow.phone)
async def get_phone(m: Message, state: FSMContext):
    phone = m.contact.phone_number if m.contact else (m.text or "").strip()
    if sum(ch.isdigit() for ch in phone) < 9:
        return await m.answer("Raqam noto'g'ri. Masalan: +998901234567")
    await state.update_data(phone=phone)
    d = await state.get_data()
    shop = await Shop.objects.filter(pk=d.get("shop_id")).afirst()
    fee = shop.delivery_fee if shop else settings.DELIVERY_FEE
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🚚 Kuryer olib ketsin (+{money(fee)})", callback_data="m:1")
    kb.button(text="🏪 O'zim olib kelaman", callback_data="m:0")
    kb.adjust(1)
    await state.set_state(Flow.method)
    await m.answer("Rahmat!", reply_markup=ReplyKeyboardRemove())
    await m.answer("Qurilmani qanday topshirasiz?", reply_markup=kb.as_markup())


@router.callback_query(Flow.method, F.data.startswith("m:"))
async def get_method(c: CallbackQuery, state: FSMContext):
    delivery = c.data.endswith("1")
    await state.update_data(delivery=delivery, address="")
    await c.answer()
    if delivery:
        await state.set_state(Flow.address)
        prof = await BotProfile.objects.filter(tg_user_id=c.from_user.id).afirst()
        if prof and prof.address:
            kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=prof.address)]], resize_keyboard=True, one_time_keyboard=True)
            await c.message.delete()
            return await c.message.answer("Manzilni yozing yoki oldingisini tanlang:", reply_markup=kb)
        await c.message.edit_text("Manzilni yozing (tuman, ko'cha, uy):")
    else:
        await c.message.delete()
        await show_confirm(c.message, state)


@router.message(Flow.address, F.text)
async def get_address(m: Message, state: FSMContext):
    await state.update_data(address=m.text.strip()[:200])
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📍 Lokatsiyamni yuborish", request_location=True)], [KeyboardButton(text=SKIP_TEXT)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await state.set_state(Flow.location)
    await m.answer("📍 Kuryer aniq topishi uchun lokatsiyangizni yuboring (ixtiyoriy):", reply_markup=kb)


@router.message(Flow.location, F.location)
async def get_location(m: Message, state: FSMContext):
    await state.update_data(latitude=m.location.latitude, longitude=m.location.longitude)
    await m.answer("✅ Lokatsiya qabul qilindi.", reply_markup=ReplyKeyboardRemove())
    await show_confirm(m, state)


@router.message(Flow.location, F.text == SKIP_TEXT)
async def skip_location(m: Message, state: FSMContext):
    await m.answer("Lokatsiya o'tkazib yuborildi.", reply_markup=ReplyKeyboardRemove())
    await show_confirm(m, state)


@router.message(Flow.location)
async def location_reminder(m: Message):
    await m.answer("Lokatsiya tugmasini bosing yoki «O'tkazib yuborish»ni tanlang.")


async def show_confirm(m: Message, state: FSMContext):
    d = await state.get_data()
    s = await Service.objects.select_related("category", "category__shop").filter(pk=d.get("sid")).afirst()
    if not s:
        await state.clear()
        return await m.answer("Xizmat topilmadi. Qaytadan urinib ko'ring.")
    shop = s.category.shop
    fee = (shop.delivery_fee if shop else settings.DELIVERY_FEE) if d["delivery"] else 0
    est = f"{money(s.price_min + fee)} – {money(s.price_max + fee)}" if s.price_max else "diagnostikadan keyin"
    way = f"🚚 Kuryer: {d['address']}" if d["delivery"] else "🏪 O'zim olib kelaman"
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Tasdiqlash", callback_data="ok")
    kb.button(text="❌ Bekor qilish", callback_data="no")
    await state.set_state(Flow.confirm)
    extra = ""
    if d.get("notes"):
        extra += f"\n📝 Izoh: {html.escape(d['notes'])}"
    if d.get("photo_id"):
        extra += "\n📷 Rasm: biriktirildi"
    if d.get("latitude") is not None:
        extra += "\n🗺 Lokatsiya: biriktirildi"
    shop_title = f"🏪 {html.escape(shop.name)}\n" if shop else ""
    await m.answer(
        f"<b>Buyurtmani tekshiring</b>\n\n{shop_title}{s.category.name} {html.escape(d['model'])}\n"
        f"Muammo: {s.name}\nTel: {d['phone']}\n{way}{extra}\nTaxminiy narx: {est}\nMuddat: {s.days}",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(Flow.confirm, F.data == "no")
async def confirm_no(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Bekor qilindi.")
    await c.message.answer("Bosh menyu:", reply_markup=await main_kb(c.from_user.id))


@router.callback_query(Flow.confirm, F.data == "ok")
async def confirm_ok(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    s = await Service.objects.select_related("category", "category__shop").filter(pk=d.get("sid")).afirst()
    if not s or (s.category.shop and not s.category.shop.is_active):
        return await c.message.edit_text("Ustaxona hozircha faol emas yoki xizmat topilmadi.")
    shop = s.category.shop
    fee = (shop.delivery_fee if shop else settings.DELIVERY_FEE) if d["delivery"] else 0
    o = await Order.objects.acreate(
        shop=shop,
        device=s.category.name,
        problem=s.name,
        model=d["model"],
        notes=d.get("notes", ""),
        name=c.from_user.full_name,
        phone=d["phone"],
        delivery=d["delivery"],
        address=d["address"],
        est_min=s.price_min + fee if s.price_max else 0,
        est_max=s.price_max + fee if s.price_max else 0,
        tg_user_id=c.from_user.id,
        tg_username=c.from_user.username or "",
        tg_name=c.from_user.full_name,
        source="bot",
        photo_id=d.get("photo_id", ""),
        latitude=d.get("latitude"),
        longitude=d.get("longitude"),
    )
    prof_defaults = {"phone": d["phone"]}
    if d.get("address"):
        prof_defaults["address"] = d["address"]
    if shop:
        prof_defaults["last_shop"] = shop
    await BotProfile.objects.aupdate_or_create(tg_user_id=c.from_user.id, defaults=prof_defaults)
    await c.message.edit_text(
        f"✅ Buyurtmangiz qabul qilindi!\n\n{order_text(o)}\n\nHolat o'zgarganda sizga xabar beramiz."
    )
    await c.message.answer("Bosh menyu:", reply_markup=await main_kb(c.from_user.id))
    await sync_to_async(notify_admins_new)(o)
    await c.answer()


# ---------------------------------------------------------------- Mijoz tasdiqlash, baho va chat
@router.callback_query(F.data.startswith("approve:"))
async def customer_approve(c: CallbackQuery):
    _, oid, val = c.data.split(":")
    o = await Order.objects.select_related("shop").filter(pk=int(oid), tg_user_id=c.from_user.id).afirst()
    if not o or o.status != "wait_approve":
        return await c.answer("Bu amal allaqachon bajarilgan.", show_alert=True)
    ok = val == "1"
    o.customer_approved = ok
    o.status = "repair" if ok else "cancelled"
    await o.asave()
    txt = "✅ Rahmat! Usta ta'mirlashni boshlaydi." if ok else "❌ Buyurtma bekor qilindi."
    await c.message.edit_text(f"{o.code}: {txt}")
    admin_msg = f"✅ Mijoz {o.code} narxni tasdiqladi!" if ok else f"❌ Mijoz {o.code} ta'mirlashni bekor qildi."
    await sync_to_async(notify_shop_text)(o.shop, admin_msg)
    await c.answer()


@router.callback_query(F.data.startswith("rate:"))
async def rate(c: CallbackQuery, state: FSMContext):
    _, oid, n = c.data.split(":")
    o = await Order.objects.select_related("shop").filter(pk=int(oid), tg_user_id=c.from_user.id).afirst()
    if not o:
        return await c.answer("Topilmadi", show_alert=True)
    o.rating = int(n)
    await o.asave(update_fields=["rating"])
    await c.message.edit_text(f"Rahmat! Bahoingiz: {'⭐' * int(n)}")
    await sync_to_async(notify_shop_text)(o.shop, f"⭐ {o.code} baho: {n}/5")
    await state.set_state(CustomerFlow.review_text)
    await state.update_data(review_oid=o.id)
    kb = InlineKeyboardBuilder()
    kb.button(text=SKIP_TEXT, callback_data="skip:review")
    await c.message.answer("Ixtiyoriy: xizmat haqida qisqa fikr yozib qoldiring:", reply_markup=kb.as_markup())
    await c.answer()


@router.callback_query(CustomerFlow.review_text, F.data == "skip:review")
async def skip_review_text(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Rahmat!")
    await c.answer()


@router.message(CustomerFlow.review_text, F.text)
async def save_review_text(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    o = await Order.objects.select_related("shop").filter(pk=d.get("review_oid"), tg_user_id=m.from_user.id).afirst()
    if o:
        o.review_text = m.text.strip()[:400]
        await o.asave(update_fields=["review_text"])
        await sync_to_async(notify_shop_text)(o.shop, f"💬 {o.code} sharh: {html.escape(o.review_text)}")
    await m.answer("Fikringiz uchun rahmat! 🙏", reply_markup=await main_kb(m.from_user.id))


@router.callback_query(F.data.startswith("cust_reply:"))
async def cust_reply_start(c: CallbackQuery, state: FSMContext):
    oid = int(c.data.split(":")[1])
    o = await Order.objects.filter(pk=oid, tg_user_id=c.from_user.id).afirst()
    if not o:
        return await c.answer("Buyurtma topilmadi", show_alert=True)
    await state.set_state(CustomerFlow.reply)
    await state.update_data(reply_oid=oid)
    await c.message.answer(f"✍️ {o.code} bo'yicha ustaga xabaringizni yozing (/cancel — bekor):")
    await c.answer()


@router.message(CustomerFlow.reply, F.text)
async def cust_reply_send(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    o = await Order.objects.select_related("shop").filter(pk=d.get("reply_oid"), tg_user_id=m.from_user.id).afirst()
    if o:
        await sync_to_async(notify_shop_text)(
            o.shop,
            f"💬 <b>Mijozdan xabar ({o.code})</b>\n👤 {html.escape(o.name)}:\n{html.escape(m.text.strip())}",
            reply_markup=admin_keyboard(o),
        )
        await m.answer("✅ Xabaringiz ustaga yuborildi.")


# ---------------------------------------------------------------- Ustaxona admin amallari
@router.callback_query(F.data.startswith("st:"))
async def set_status(c: CallbackQuery):
    _, oid, st = c.data.split(":")
    o = await Order.objects.select_related("shop").filter(pk=int(oid)).afirst()
    if not o:
        return await c.answer("Bu buyurtma bazada topilmadi.", show_alert=True)
    if not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    o.status = st
    await o.asave()
    try:
        await c.message.edit_text(order_text(o, admin_view=True), reply_markup=akb(o))
    except TelegramBadRequest:
        pass
    await c.answer("Yangilandi ✅")


@router.callback_query(F.data.startswith("markpaid:"))
async def mark_paid_cb(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    o = await Order.objects.select_related("shop").filter(pk=oid).afirst()
    if not o or not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    if not o.paid:
        o.paid = True
        o.paid_at = timezone.now()
        await o.asave(update_fields=["paid", "paid_at"])
    try:
        await c.message.edit_text(order_text(o, admin_view=True), reply_markup=akb(o))
    except TelegramBadRequest:
        pass
    await c.answer("To'langan deb belgilandi ✅")


@router.callback_query(F.data.startswith("askprice:"))
async def ask_price_start(c: CallbackQuery, state: FSMContext):
    oid = int(c.data.split(":")[1])
    o = await Order.objects.select_related("shop").filter(pk=oid).afirst()
    if not o or not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await state.set_state(AdminFlow.price)
    await state.update_data(price_oid=oid)
    await c.message.answer(f"💵 {o.code} uchun yakuniy narxni so'mda yozing (masalan: 350000):\n(/cancel — bekor)")
    await c.answer()


@router.message(AdminFlow.price, F.text)
async def ask_price_save(m: Message, state: FSMContext):
    txt = m.text.strip().replace(" ", "")
    if not txt.isdigit() or int(txt) <= 0:
        return await m.answer("Faqat musbat raqam yozing, masalan: 350000")
    d = await state.get_data()
    await state.clear()
    o = await Order.objects.select_related("shop").filter(pk=d.get("price_oid")).afirst()
    if not o or not can_manage_order(m.from_user.id, o):
        return await m.answer("Buyurtma topilmadi.")
    o.final_price = int(txt)
    await o.asave()
    await m.answer(f"✅ {o.code} yakuniy narxi saqlandi:\n\n{order_text(o, admin_view=True)}", reply_markup=akb(o))


@router.callback_query(F.data.startswith("askparts:"))
async def ask_parts_start(c: CallbackQuery, state: FSMContext):
    oid = int(c.data.split(":")[1])
    o = await Order.objects.select_related("shop").filter(pk=oid).afirst()
    if not o or not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await state.set_state(AdminFlow.parts)
    await state.update_data(parts_oid=oid)
    await c.message.answer(f"🔩 {o.code} uchun ehtiyot qism xarajatini so'mda yozing (masalan: 150000):\n(/cancel — bekor)")
    await c.answer()


@router.message(AdminFlow.parts, F.text)
async def ask_parts_save(m: Message, state: FSMContext):
    txt = m.text.strip().replace(" ", "")
    if not txt.isdigit():
        return await m.answer("Faqat raqam yozing, masalan: 150000 (yoki 0)")
    d = await state.get_data()
    await state.clear()
    o = await Order.objects.select_related("shop").filter(pk=d.get("parts_oid")).afirst()
    if not o or not can_manage_order(m.from_user.id, o):
        return await m.answer("Buyurtma topilmadi.")
    o.parts_cost = int(txt)
    await o.asave(update_fields=["parts_cost"])
    await m.answer(f"✅ Qism xarajati saqlandi:\n\n{order_text(o, admin_view=True)}", reply_markup=akb(o))


@router.callback_query(F.data.startswith("askphoto:"))
async def ask_done_photo_start(c: CallbackQuery, state: FSMContext):
    oid = int(c.data.split(":")[1])
    o = await Order.objects.select_related("shop").filter(pk=oid).afirst()
    if not o or not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    if not o.tg_user_id:
        return await c.answer("Mijoz Telegramga ulanmagan.", show_alert=True)
    await state.set_state(AdminFlow.done_photo)
    await state.update_data(photo_oid=oid)
    await c.message.answer(
        f"📷 {o.code} mijoziga yuboriladigan tayyor qurilma rasmini tashlang "
        "(xohlasangiz rasm ostiga izoh yozing).\n(/cancel — bekor)"
    )
    await c.answer()


@router.message(AdminFlow.done_photo, F.photo)
async def ask_done_photo_send(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    o = await Order.objects.select_related("shop").filter(pk=d.get("photo_oid")).afirst()
    if not o or not o.tg_user_id or not can_manage_order(m.from_user.id, o):
        return await m.answer("Yuborib bo'lmadi.")
    note = html.escape(m.caption.strip()) if m.caption else "Qurilmangiz ta'mirlangan holatda!"
    await bot.send_photo(
        o.tg_user_id,
        photo=m.photo[-1].file_id,
        caption=f"📷 <b>Buyurtma {o.code}</b>\n{note}",
    )
    await m.answer("✅ Rasm mijozga yuborildi.")


@router.message(AdminFlow.done_photo)
async def ask_done_photo_rem(m: Message):
    await m.answer("Iltimos, rasm yuboring yoki bekor qilish uchun /cancel yozing.")


@router.callback_query(F.data.startswith("askmsg:"))
async def ask_msg_start(c: CallbackQuery, state: FSMContext):
    oid = int(c.data.split(":")[1])
    o = await Order.objects.select_related("shop").filter(pk=oid).afirst()
    if not o or not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    if not o.tg_user_id:
        return await c.answer("Mijoz Telegramga ulanmagan.", show_alert=True)
    await state.set_state(AdminFlow.msg)
    await state.update_data(msg_oid=oid)
    await c.message.answer(f"💬 {o.code} mijoziga yuboriladigan xabarni yozing (/cancel — bekor):")
    await c.answer()


@router.message(AdminFlow.msg, F.text)
async def ask_msg_send(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    o = await Order.objects.select_related("shop").filter(pk=d.get("msg_oid")).afirst()
    if not o or not o.tg_user_id or not can_manage_order(m.from_user.id, o):
        return await m.answer("Yuborib bo'lmadi.")
    kb = InlineKeyboardBuilder()
    kb.button(text="↩️ Javob yozish", callback_data=f"cust_reply:{o.id}")
    await bot.send_message(
        o.tg_user_id,
        f"💬 <b>Ustaxonadan xabar ({o.code})</b>:\n{html.escape(m.text.strip())}",
        reply_markup=kb.as_markup(),
    )
    await m.answer("✅ Xabar mijozga yuborildi.")


@router.message(Cmd("narx"))
async def set_price_cmd(m: Message, command: CommandObject):
    parsed = parse_narx_args(command.args or "")
    if not parsed:
        return await m.answer("Format: <code>/narx UST-1005 350000</code>")
    pk, summa = parsed
    o = await Order.objects.select_related("shop").filter(pk=pk).afirst()
    if not o or not can_manage_order(m.from_user.id, o):
        return await m.answer("Buyurtma topilmadi yoki ruxsat yo'q.")
    o.final_price = summa
    await o.asave()
    await m.answer(f"✅ {o.code} yakuniy narxi: {money(summa)}\n\n{order_text(o, admin_view=True)}", reply_markup=akb(o))


@router.message(Cmd("javob"))
async def reply_cmd(m: Message, command: CommandObject, bot: Bot):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) < 2:
        return await m.answer("Format: <code>/javob UST-1005 Xabar matni</code>")
    pk = parse_code(parts[0])
    o = await Order.objects.select_related("shop").filter(pk=pk).afirst() if pk else None
    if not o or not can_manage_order(m.from_user.id, o):
        return await m.answer("Buyurtma topilmadi yoki ruxsat yo'q.")
    if not o.tg_user_id:
        return await m.answer("Mijoz Telegramga ulanmagan.")
    kb = InlineKeyboardBuilder()
    kb.button(text="↩️ Javob yozish", callback_data=f"cust_reply:{o.id}")
    await bot.send_message(
        o.tg_user_id,
        f"💬 <b>Ustaxonadan xabar ({o.code})</b>:\n{html.escape(parts[1].strip())}",
        reply_markup=kb.as_markup(),
    )
    await m.answer("✅ Yuborildi.")


# ---------------------------------------------------------------- Telegram Payments (Mijoz to'lovi)
def invoice_params(o):
    return dict(
        title=f"Buyurtma {o.code}"[:32],
        description=f"{o.device} {o.model}: {o.problem}"[:255],
        payload=payload_for(o.id),
        provider_token=settings.PAYMENT_TOKEN,
        currency=CURRENCY,
        prices=[LabeledPrice(label="Ta'mir xizmati", amount=to_tiyin(o.final_price))],
    )


async def send_invoice_to(bot: Bot, chat_id, o):
    try:
        await bot.send_invoice(chat_id=chat_id, **invoice_params(o))
    except Exception as e:
        return str(e)[:150]
    return None


@router.callback_query(F.data.startswith("payreq:"))
async def pay_request(c: CallbackQuery, bot: Bot):
    o = await Order.objects.select_related("shop").filter(pk=int(c.data.split(":")[1])).afirst()
    if not o or not can_manage_order(c.from_user.id, o):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    if not settings.PAYMENT_TOKEN:
        return await c.answer("PAYMENT_TOKEN sozlanmagan (.env).", show_alert=True)
    if not o.final_price:
        return await c.answer(f"Avval narx qo'ying: /narx {o.code} 350000", show_alert=True)
    if o.paid:
        return await c.answer("Bu buyurtma allaqachon to'langan.", show_alert=True)
    if not o.tg_user_id:
        return await c.answer("Mijoz Telegramga ulanmagan.", show_alert=True)
    err = await send_invoice_to(bot, o.tg_user_id, o)
    await c.answer(f"Xato: {err}" if err else "Hisob mijozga yuborildi ✅", show_alert=bool(err))


@router.callback_query(F.data.startswith("pay:"))
async def pay_now(c: CallbackQuery, bot: Bot):
    o = await Order.objects.filter(pk=int(c.data.split(":")[1]), tg_user_id=c.from_user.id).afirst()
    if not settings.PAYMENT_TOKEN or not o or not o.final_price:
        return await c.answer("To'lov hozir mavjud emas.", show_alert=True)
    if o.paid:
        return await c.answer("Allaqachon to'langan ✅", show_alert=True)
    err = await send_invoice_to(bot, c.from_user.id, o)
    await c.answer("Xato, keyinroq urinib ko'ring." if err else None, show_alert=bool(err))


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    pk = payload_id(q.invoice_payload)
    o = await Order.objects.filter(pk=pk).afirst() if pk else None
    if not o or o.paid:
        return await q.answer(ok=False, error_message="Buyurtma topilmadi yoki allaqachon to'langan.")
    if not amount_ok(q.total_amount, q.currency, o.final_price):
        return await q.answer(ok=False, error_message="Narx o'zgargan, qaytadan urinib ko'ring.")
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def paid_ok(m: Message):
    sp = m.successful_payment
    pk = payload_id(sp.invoice_payload)
    o = await Order.objects.select_related("shop").filter(pk=pk).afirst() if pk else None
    if not o:
        return await m.answer("To'lov qabul qilindi, lekin buyurtma topilmadi.")
    o.paid, o.paid_at = True, timezone.now()
    o.pay_charge_id = sp.telegram_payment_charge_id
    await o.asave(update_fields=["paid", "paid_at", "pay_charge_id"])
    await sync_to_async(notify_shop_text)(o.shop, f"💰 To'lov qabul qilindi\n\n{order_text(o)}")
    await m.answer(f"✅ To'lov qabul qilindi. Rahmat!\n{o.code} — {money(o.final_price)}")


# ---------------------------------------------------------------- Buyurtmalar ro'yxati va qidiruv (Admin)
async def send_orders_page(target: Message, uid: int, mode: str, page: int = 0, edit=False):
    shops = await managed_shops(uid)
    if not shops:
        return
    qs = Order.objects.select_related("shop").filter(shop__in=shops)
    if mode == "new":
        qs = qs.filter(status="new")
        empty = "Yangi buyurtma yo'q 👍"
    else:
        qs = qs.exclude(status__in=["done", "cancelled"])
        empty = "Faol buyurtmalar yo'q."

    total = await qs.acount()
    if not total:
        return await (target.edit_text(empty) if edit else target.answer(empty))

    offset = page * PAGE_SIZE
    rows = [o async for o in qs[offset:offset + PAGE_SIZE]]
    for o in rows:
        await target.answer(order_text(o, admin_view=True), reply_markup=akb(o))

    if total > PAGE_SIZE:
        nav = InlineKeyboardBuilder()
        if page > 0:
            nav.button(text="⬅️ Oldingi", callback_data=f"pg:{mode}:{page - 1}")
        if offset + PAGE_SIZE < total:
            nav.button(text="Keyingi ➡️", callback_data=f"pg:{mode}:{page + 1}")
        await target.answer(f"Sahifa {page + 1}/{(total - 1) // PAGE_SIZE + 1} (jami: {total})", reply_markup=nav.as_markup())


@router.callback_query(F.data.startswith("pg:"))
async def cb_orders_page(c: CallbackQuery):
    _, mode, pg = c.data.split(":")
    await c.answer()
    await send_orders_page(c.message, c.from_user.id, mode, int(pg))


@router.message(F.text == "🆕 Yangi buyurtmalar")
async def admin_new(m: Message):
    await send_orders_page(m, m.from_user.id, "new", 0)


@router.message(Cmd("orders"))
@router.message(F.text == "📋 Faol buyurtmalar")
async def admin_orders(m: Message):
    await send_orders_page(m, m.from_user.id, "active", 0)


@router.message(Cmd("qidir"))
async def admin_search(m: Message, command: CommandObject):
    shops = await managed_shops(m.from_user.id)
    if not shops:
        return
    q = (command.args or "").strip()
    if not q:
        return await m.answer("Format: <code>/qidir UST-1005</code> yoki telefon raqami")
    pk = parse_code(q)
    cond = Q(phone__icontains=q) | Q(name__icontains=q) | Q(model__icontains=q)
    if pk:
        cond |= Q(pk=pk)
    rows = [o async for o in Order.objects.select_related("shop").filter(shop__in=shops).filter(cond)[:10]]
    if not rows:
        return await m.answer("Hech narsa topilmadi.")
    for o in rows:
        await m.answer(order_text(o, admin_view=True), reply_markup=akb(o))


@router.message(Cmd("stats"))
async def stats(m: Message):
    shops = await managed_shops(m.from_user.id)
    if not shops:
        return
    qs = Order.objects.filter(shop__in=shops)
    total = await qs.acount()
    done = await qs.filter(status="done").acount()
    rev = (await qs.filter(paid=True).aaggregate(s=Sum("final_price")))["s"] or 0
    parts = (await qs.filter(paid=True).aaggregate(s=Sum("parts_cost")))["s"] or 0
    avg = (await qs.filter(rating__isnull=False).aaggregate(a=Avg("rating")))["a"]
    await m.answer(
        f"📊 <b>Statistika</b>\nJami buyurtmalar: {total}\nTopshirilgan: {done}\n"
        f"Tushum: {money(rev)}\nSof foyda: {money(rev - parts)}\n"
        f"O'rtacha baho: {round(avg, 1) if avg else '—'}"
    )


@router.message(Cmd("hisobot"))
async def daily_report_cmd(m: Message):
    shops = await managed_shops(m.from_user.id)
    if not shops:
        return
    for s in shops[:5]:
        txt = await sync_to_async(build_daily_report_text)(s)
        await m.answer(txt)


# ---------------------------------------------------------------- Xizmat narxlarini tahrirlash (Botdan)
async def show_edit_categories(target: Message, shop: Shop, edit: bool = False):
    kb = InlineKeyboardBuilder()
    async for cat in Category.objects.filter(shop=shop):
        kb.button(text=f"{cat.icon} {cat.name}", callback_data=f"escat:{cat.id}")
    kb.adjust(1)
    if not kb.buttons:
        return await target.answer("Bu ustaxonada hali xizmatlar yo'q.")
    txt = f"⚙️ <b>{html.escape(shop.name)}</b> — qaysi bo'lim narxini tahrirlaysiz?"
    if edit:
        await target.edit_text(txt, reply_markup=kb.as_markup())
    else:
        await target.answer(txt, reply_markup=kb.as_markup())


@router.message(Cmd("narxlar"))
@router.message(F.text == "⚙️ Narx tahrirlash")
async def edit_services_menu(m: Message):
    shops = await managed_shops(m.from_user.id)
    if not shops:
        return
    if len(shops) == 1:
        return await show_edit_categories(m, shops[0])
    kb = InlineKeyboardBuilder()
    for s in shops[:20]:
        kb.button(text=f"🏪 {s.name}", callback_data=f"esshop:{s.id}")
    kb.adjust(1)
    await m.answer("Qaysi ustaxona narxlarini tahrirlaysiz?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("esshop:"))
async def cb_es_shop(c: CallbackQuery):
    s = await Shop.objects.filter(pk=int(c.data.split(":")[1])).afirst()
    if not s or not (is_owner(c.from_user.id) or c.from_user.id in s.admin_id_list):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer()
    await show_edit_categories(c.message, s, edit=True)


@router.callback_query(F.data.startswith("escat:"))
async def cb_es_cat(c: CallbackQuery):
    cat = await Category.objects.select_related("shop").filter(pk=int(c.data.split(":")[1])).afirst()
    if not cat or not cat.shop or not (is_owner(c.from_user.id) or c.from_user.id in cat.shop.admin_id_list):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    kb = InlineKeyboardBuilder()
    async for sv in Service.objects.filter(category=cat):
        p_txt = f"{sv.price_min:,}–{sv.price_max:,}".replace(",", " ") if sv.price_max else "diagnostika"
        kb.button(text=f"{sv.name} ({p_txt})", callback_data=f"esvc:{sv.id}")
    kb.button(text=BACK_TEXT, callback_data=f"esshop:{cat.shop_id}")
    kb.adjust(1)
    await c.answer()
    await safe_edit_text(c.message, f"{cat.icon} <b>{html.escape(cat.name)}</b> — xizmatni tanlang:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("esvc:"))
async def cb_es_pick(c: CallbackQuery, state: FSMContext):
    sv = await Service.objects.select_related("category", "category__shop").filter(pk=int(c.data.split(":")[1])).afirst()
    if not sv or not sv.category.shop or not (is_owner(c.from_user.id) or c.from_user.id in sv.category.shop.admin_id_list):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await state.set_state(AdminFlow.svc_price)
    await state.update_data(edit_svc_id=sv.id)
    cur = f"{money(sv.price_min)} – {money(sv.price_max)}" if sv.price_max else "diagnostikadan keyin"
    await c.message.answer(
        f"⚙️ <b>{html.escape(sv.category.name)}: {html.escape(sv.name)}</b>\n"
        f"Hozirgi narx: {cur}\n\n"
        "Yangi narxni yozing:\n"
        "• Oraliq: <code>250000 600000</code>\n"
        "• Bitta narx: <code>250000</code>\n"
        "• Diagnostika: <code>0</code>\n(/cancel — bekor)"
    )
    await c.answer()


@router.message(AdminFlow.svc_price, F.text)
async def save_es_price(m: Message, state: FSMContext):
    parts = m.text.strip().replace(",", " ").split()
    nums = [int(p) for p in parts if p.isdigit()]
    if not nums or len(nums) > 2:
        return await m.answer("Noto'g'ri format. Masalan: <code>250000 600000</code> yoki <code>250000</code>")
    pmin = nums[0]
    pmax = nums[1] if len(nums) == 2 else nums[0]
    if pmax < pmin:
        pmin, pmax = pmax, pmin
    d = await state.get_data()
    await state.clear()
    sv = await Service.objects.select_related("category", "category__shop").filter(pk=d.get("edit_svc_id")).afirst()
    if not sv:
        return await m.answer("Xizmat topilmadi.")
    sv.price_min = pmin
    sv.price_max = pmax
    await sv.asave(update_fields=["price_min", "price_max"])
    txt = f"{money(pmin)} – {money(pmax)}" if pmax else "diagnostikadan keyin"
    await m.answer(
        f"✅ Yangilandi: <b>{html.escape(sv.name)}</b> → {txt}",
        reply_markup=await main_kb(m.from_user.id),
    )


async def aget_solo():
    obj = await PlatformSettings.objects.afirst()
    if obj:
        return obj
    return await sync_to_async(PlatformSettings.get_solo)()


# ---------------------------------------------------------------- Ustaxona obunasi (Botdan to'lov)
async def send_shop_billing_card(target: Message, shop: Shop, edit: bool = False):
    ps = await aget_solo()
    fee = shop.monthly_fee or ps.monthly_price
    status_txt = "✅ Faol" if shop.is_active else "⛔ Muddati tugagan / Bloklangan"
    card_block = ""
    if ps.card_number:
        holder = f" ({html.escape(ps.card_holder)})" if ps.card_holder else ""
        card_block += f"\n💳 Karta: <code>{html.escape(ps.card_number)}</code>{holder}"
    if ps.bank_details:
        card_block += f"\n🏦 {html.escape(ps.bank_details)}"
    if not card_block:
        contact = f"{ps.support_phone} {ps.support_tg}".strip() or "administrator"
        card_block = f"\n📞 Karta olish uchun bog'laning: {html.escape(contact)}"

    text = (
        f"💳 <b>Obuna holati — {html.escape(shop.name)}</b>\n\n"
        f"Holat: <b>{status_txt}</b> ({shop.get_sub_status_display()})\n"
        f"⏳ Qolgan muddat: <b>{shop.days_left} kun</b> ({shop.expires_at:%d.%m.%Y H:i} gacha)\n"
        f"💰 Oylik tarif: <b>{money(fee)} / oy</b>\n"
        f"{card_block}\n\n"
        "To'lovni o'tkazib, pastdagi tugma orqali chek rasmini yuboring 👇"
    )
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🧾 Chek yuborish (1 oy · {money(fee)})", callback_data=f"subpay:{shop.id}:1")
    kb.button(text=f"🧾 Chek yuborish (3 oy · {money(fee * 3)})", callback_data=f"subpay:{shop.id}:3")
    if settings.SITE_URL.startswith("https://") and (
        ps.payme_merchant_id or (ps.click_service_id and ps.click_merchant_id)
    ):
        kb.button(text="🌐 Payme / Click orqali (saytda)", url=f"{settings.SITE_URL}/s/{shop.slug}/billing/")
    kb.adjust(1)
    if edit:
        await target.edit_text(text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())


@router.message(Cmd("obuna"))
@router.message(F.text == "💳 Obunam")
async def my_subscription(m: Message):
    shops = await managed_shops(m.from_user.id)
    if not shops:
        return
    if len(shops) == 1:
        return await send_shop_billing_card(m, shops[0])
    kb = InlineKeyboardBuilder()
    for s in shops[:20]:
        st = "✅" if s.is_active else "⛔"
        kb.button(text=f"{st} {s.name} ({s.days_left} kun)", callback_data=f"subshop:{s.id}")
    kb.adjust(1)
    await m.answer("Qaysi ustaxonaning obunasini ko'rasiz?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("subshop:"))
async def cb_sub_shop(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    s = await Shop.objects.filter(pk=sid).afirst()
    if not s or not (is_owner(c.from_user.id) or c.from_user.id in s.admin_id_list):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer()
    await send_shop_billing_card(c.message, s, edit=True)


@router.callback_query(F.data.startswith("subpay:"))
async def cb_sub_pay_start(c: CallbackQuery, state: FSMContext):
    _, sid, months_str = c.data.split(":")
    s = await Shop.objects.filter(pk=int(sid)).afirst()
    if not s or not (is_owner(c.from_user.id) or c.from_user.id in s.admin_id_list):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    months = max(1, min(12, int(months_str)))
    ps = await aget_solo()
    fee = s.monthly_fee or ps.monthly_price
    total = fee * months
    await state.set_state(BillingFlow.receipt)
    await state.update_data(bill_shop_id=s.id, bill_months=months)
    card_info = f"\n💳 Karta: <code>{html.escape(ps.card_number)}</code>" if ps.card_number else ""
    if ps.card_holder:
        card_info += f" ({html.escape(ps.card_holder)})"
    await c.message.answer(
        f"🧾 <b>{html.escape(s.name)}</b> — {months} oylik obuna\n"
        f"💰 Summa: <b>{money(total)}</b>{card_info}\n\n"
        "To'lov cheki rasmini (skrinshot) shu yerga yuboring.\n(Bekor qilish: /cancel)"
    )
    await c.answer()


def _create_bot_billing_payment(shop, months, amount, img_bytes, ext, username):
    bp = BillingPayment(
        shop=shop,
        amount=amount,
        months=months,
        method="card",
        status="pending",
        comment=f"Bot orqali chek (@{username})" if username else "Bot orqali chek",
    )
    bp.receipt.save(f"tg_chek_{shop.id}.{ext}", ContentFile(img_bytes), save=True)
    notify_owners_billing(bp)
    return bp


@router.message(BillingFlow.receipt, F.photo)
@router.message(BillingFlow.receipt, F.document)
async def handle_sub_receipt(m: Message, state: FSMContext, bot: Bot):
    if m.document and not (m.document.mime_type or "").startswith("image/"):
        return await m.answer("Iltimos, to'lov chekining rasm (skrinshot) faylini yuboring.")
    d = await state.get_data()
    s = await Shop.objects.filter(pk=d.get("bill_shop_id")).afirst()
    if not s:
        await state.clear()
        return await m.answer("Ustaxona topilmadi.", reply_markup=await main_kb(m.from_user.id))
    months = int(d.get("bill_months") or 1)
    ps = await aget_solo()
    amount = (s.monthly_fee or ps.monthly_price) * months

    buf = io.BytesIO()
    if m.photo:
        await bot.download(m.photo[-1], destination=buf)
        ext = "jpg"
    else:
        await bot.download(m.document, destination=buf)
        ext = (m.document.file_name or "png").rsplit(".", 1)[-1][:5] or "png"

    await state.clear()
    bp = await sync_to_async(_create_bot_billing_payment)(
        s, months, amount, buf.getvalue(), ext, m.from_user.username or ""
    )
    await m.answer(
        f"✅ Chek qabul qilindi (#{bp.id})!\n"
        f"Summa: <b>{money(bp.amount)}</b> ({months} oy)\n"
        "Platforma egasi tasdiqlashi bilan obunangiz avtomatik uzaytiriladi.",
        reply_markup=await main_kb(m.from_user.id),
    )


@router.message(BillingFlow.receipt)
async def sub_receipt_reminder(m: Message):
    await m.answer("Iltimos, to'lov cheki rasmini yuboring yoki bekor qilish uchun /cancel yozing.")


# ---------------------------------------------------------------- Platforma Egasi (Superadmin)
@router.message(Cmd("owner"))
@router.message(F.text == "👑 Platforma egasi")
async def owner_panel_bot(m: Message):
    if not is_owner(m.from_user.id):
        return
    ps = await sync_to_async(PlatformSettings.get_solo)()
    shops = [s async for s in Shop.objects.all()]
    pending = await BillingPayment.objects.filter(status="pending").acount()
    rev = (await BillingPayment.objects.filter(status="paid").aaggregate(s=Sum("amount")))["s"] or 0
    active_cnt = sum(1 for s in shops if s.is_active)

    lines = [
        f"👑 <b>Platforma boshqaruvi</b>\n"
        f"🏪 Ustaxonalar: {len(shops)} ta (faol: {active_cnt})\n"
        f"⏳ Kutilayotgan to'lovlar: {pending} ta\n"
        f"💰 Jami obuna tushumi: {money(rev)}\n"
    ]
    kb = InlineKeyboardBuilder()
    for s in shops[:12]:
        st = "✅" if s.is_active else "⛔"
        fee = s.monthly_fee or ps.monthly_price
        lines.append(f"{st} <b>{html.escape(s.name)}</b> — {s.expires_at:%d.%m.%Y} ({money(fee)}/oy)")
        kb.button(text=f"➕30k: {s.name[:16]}", callback_data=f"own_ext:{s.id}:30")
        kb.button(text=f"⛔ Blok: {s.name[:14]}", callback_data=f"own_blk:{s.id}")
    kb.adjust(2)
    await m.answer("\n".join(lines), reply_markup=kb.as_markup() if kb.buttons else None)


@router.callback_query(F.data.startswith("own_ext:"))
async def owner_extend_cb(c: CallbackQuery):
    if not is_owner(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    _, sid, days = c.data.split(":")
    s = await Shop.objects.filter(pk=int(sid)).afirst()
    if not s:
        return await c.answer("Topilmadi", show_alert=True)
    await sync_to_async(s.extend_days)(int(days), "active")
    await sync_to_async(notify_shop_text)(s, f"✅ Ustaxona obunasi {days} kunga uzaytirildi ({s.expires_at:%d.%m.%Y} gacha).")
    await c.answer(f"{s.name} +{days} kun uzaytirildi ✅", show_alert=True)


@router.callback_query(F.data.startswith("own_blk:"))
async def owner_block_cb(c: CallbackQuery):
    if not is_owner(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    s = await Shop.objects.filter(pk=int(c.data.split(":")[1])).afirst()
    if not s:
        return await c.answer("Topilmadi", show_alert=True)
    s.sub_status = "blocked"
    await s.asave(update_fields=["sub_status"])
    await c.answer(f"{s.name} bloklandi ⛔", show_alert=True)


@router.callback_query(F.data.startswith("bill_ok:"))
async def owner_bill_approve(c: CallbackQuery):
    if not is_owner(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    bp = await BillingPayment.objects.select_related("shop").filter(pk=int(c.data.split(":")[1])).afirst()
    if not bp:
        return await c.answer("To'lov topilmadi", show_alert=True)
    ok = await sync_to_async(bp.approve)(f"tg:{c.from_user.id}")
    if not ok:
        return await c.answer("Allaqachon tasdiqlangan.", show_alert=True)
    await sync_to_async(notify_shop_text)(
        bp.shop,
        f"✅ <b>Obuna to'lovingiz tasdiqlandi!</b>\nSumma: {money(bp.amount)} ({bp.months} oy)\n"
        f"Amal qilish muddati: {bp.shop.expires_at:%d.%m.%Y} gacha",
    )
    txt = f"✅ Tasdiqlandi (#{bp.id}) — {bp.shop.name} +{bp.months * 30} kun"
    try:
        if c.message.photo:
            await c.message.edit_caption(caption=txt)
        else:
            await c.message.edit_text(txt)
    except TelegramBadRequest:
        pass
    await c.answer("Tasdiqlandi ✅")


@router.callback_query(F.data.startswith("bill_no:"))
async def owner_bill_reject(c: CallbackQuery):
    if not is_owner(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    bp = await BillingPayment.objects.select_related("shop").filter(pk=int(c.data.split(":")[1])).afirst()
    if not bp or bp.status != "pending":
        return await c.answer("Topilmadi yoki allaqachon ko'rib chiqilgan.", show_alert=True)
    bp.status = "rejected"
    bp.reviewed_by = f"tg:{c.from_user.id}"
    await bp.asave(update_fields=["status", "reviewed_by"])
    await sync_to_async(notify_shop_text)(bp.shop, "❌ Yuborilgan to'lov cheki rad etildi. Administrator bilan bog'laning.")
    txt = f"❌ Rad etildi (#{bp.id}) — {bp.shop.name}"
    try:
        if c.message.photo:
            await c.message.edit_caption(caption=txt)
        else:
            await c.message.edit_text(txt)
    except TelegramBadRequest:
        pass
    await c.answer("Rad etildi")


@router.message(Cmd("backup"))
async def backup_db(m: Message):
    if not is_owner(m.from_user.id):
        return
    db_path = Path(settings.BASE_DIR) / "db.sqlite3"
    if not db_path.exists():
        return await m.answer("Baza fayli topilmadi.")
    await m.answer_document(FSInputFile(str(db_path)), caption=f"💾 Baza zaxirasi ({timezone.now():%d.%m.%Y %H:%M})")


async def subscription_loop():
    """Har 15 daqiqada kunlik hisobotni va har 6 soatda obuna muddatlarini tekshiradi."""
    tick = 0
    while True:
        try:
            if tick % 24 == 0:
                await sync_to_async(run_subscription_checks)()
            await sync_to_async(send_daily_reports)()
        except Exception as e:
            log.error("Fon tekshirish xatosi: %s", e)
        tick += 1
        await asyncio.sleep(900)


_webhook_lock = threading.Lock()
_webhook_loop = None
_webhook_runtime = {}


def _ensure_webhook_loop():
    """Doimiy fon asyncio event loop: har bir webhook so'rovida yangi TLS ulanish ochmaslik uchun."""
    global _webhook_loop
    with _webhook_lock:
        if _webhook_loop is None or _webhook_loop.is_closed():
            loop = asyncio.new_event_loop()
            t = threading.Thread(target=loop.run_forever, daemon=True, name="tg-webhook-loop")
            t.start()
            _webhook_loop = loop
        return _webhook_loop


def build_bot_and_dp():
    proxy = (
        os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("http_proxy")
    )
    session = AiohttpSession(proxy=proxy) if proxy else None
    bot = Bot(settings.BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode="HTML"))
    if router.parent_router is not None:
        # Har bir yangi Dispatcher uchun router xavfsiz ajratiladi
        router._parent_router = None
    dp = Dispatcher(storage=DjangoDBStorage())
    dp.include_router(router)
    return bot, dp


def process_webhook_update(raw_update: dict):
    """Telegram webhook orqali kelgan update ni doimiy loop va keep-alive sessiya bilan qayta ishlaydi."""
    from django.db import close_old_connections

    loop = _ensure_webhook_loop()

    async def _feed():
        await sync_to_async(close_old_connections)()
        key = (settings.BOT_TOKEN, id(loop))
        rt = _webhook_runtime.get(key)
        if rt is None:
            with _webhook_lock:
                rt = _webhook_runtime.get(key)
                if rt is None:
                    rt = build_bot_and_dp()
                    _webhook_runtime[key] = rt
        bot, dp = rt
        try:
            await dp.feed_raw_update(bot, raw_update)
        finally:
            await sync_to_async(close_old_connections)()

    fut = asyncio.run_coroutine_threadsafe(_feed(), loop)
    fut.result(timeout=30)


async def configure_bot_ui(bot: Bot):
    tasks = [
        bot.set_my_commands([
            BotCommand(command="start", description="Boshlash va menyu"),
            BotCommand(command="help", description="Qo'llanma va yordam"),
            BotCommand(command="cancel", description="Amalni bekor qilish"),
            BotCommand(command="sayt", description="Sayt havolasi"),
            BotCommand(command="lokatsiya", description="Ustaxona manzili va xarita"),
            BotCommand(command="setloc", description="Turgan joyni saqlash (admin)"),
            BotCommand(command="myid", description="Telegram ID ni bilish"),
            BotCommand(command="orders", description="Faol buyurtmalar (admin)"),
            BotCommand(command="qidir", description="Buyurtma qidirish (admin)"),
            BotCommand(command="stats", description="Statistika (admin)"),
            BotCommand(command="hisobot", description="Bugungi hisobot (admin)"),
            BotCommand(command="narxlar", description="Narxlarni tahrirlash (admin)"),
            BotCommand(command="obuna", description="Obuna va to'lov (admin)"),
            BotCommand(command="owner", description="Platforma egasi paneli"),
        ])
    ]
    if settings.SITE_URL.startswith("https://"):
        tasks.append(
            bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="🌐 Sayt", web_app=WebAppInfo(url=settings.SITE_URL))
            )
        )
    res = await asyncio.gather(*tasks, return_exceptions=True)
    for r in res:
        if isinstance(r, Exception):
            log.warning("Bot UI sozlashda xato: %s", r)


class Command(BaseCommand):
    help = "Telegram botni ishga tushiradi"

    def handle(self, *args, **opts):
        logging.basicConfig(level=logging.INFO)
        if not settings.BOT_TOKEN:
            self.stderr.write("BOT_TOKEN topilmadi. .env faylini to'ldiring.")
            return

        async def run():
            while True:
                bot, dp = build_bot_and_dp()
                checker = None
                try:
                    await configure_bot_ui(bot)
                    checker = asyncio.create_task(subscription_loop())
                    await dp.start_polling(bot)
                    break
                except (KeyboardInterrupt, asyncio.CancelledError):
                    break
                except Exception as e:
                    log.warning("Bot ulanishida xato (%s). 5 soniyadan keyin qayta uriniladi...", e)
                    await asyncio.sleep(5)
                finally:
                    if checker:
                        checker.cancel()
                    await bot.session.close()

        asyncio.run(run())
