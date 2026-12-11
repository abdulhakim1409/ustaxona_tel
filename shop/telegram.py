"""Telegram Bot API bilan ishlash: xabarnomalar, cheklar va dinamik tugmalar."""
import hashlib
import html
import json
import logging
import mimetypes
import os
import threading
import urllib.error
import urllib.request
import uuid

from django.conf import settings

log = logging.getLogger(__name__)


def webhook_secret():
    """Telegram webhook URL uchun barqaror maxfiy kalit."""
    raw = f"{settings.BOT_TOKEN}:{settings.SECRET_KEY}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def money(n):
    return f"{int(n):,}".replace(",", " ") + " so'm"


def api(method, **payload):
    """Telegram API chaqiruvi. Xato bo'lsa ham dastur to'xtamaydi."""
    if not settings.BOT_TOKEN:
        return {"ok": False, "error": "BOT_TOKEN yo'q"}
    clean_payload = {k: v for k, v in payload.items() if v is not None}
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{settings.BOT_TOKEN}/{method}",
        data=json.dumps(clean_payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="ignore")
        log.error("Telegram xatosi (%s): %s %s", method, e.code, body)
        return {"ok": False, "error": body}
    except Exception as e:
        log.error("Telegram ulanish xatosi (%s): %s", method, e)
        return {"ok": False, "error": str(e)}


def api_send_file(chat_id, field, file_path, **fields):
    """Mahalliy faylni (masalan, rasm yoki chek) Telegramga yuboradi."""
    if not settings.BOT_TOKEN or not file_path or not os.path.exists(file_path):
        return {"ok": False, "error": "Fayl yoki token yo'q"}
    boundary = uuid.uuid4().hex
    parts = []
    fields["chat_id"] = str(chat_id)
    for k, v in fields.items():
        if v is None:
            continue
        val = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{val}\r\n'.encode()
        )
    fname = os.path.basename(file_path)
    ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
    with open(file_path, "rb") as f:
        data_bytes = f.read()
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{fname}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n".encode()
        + data_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    method = "sendPhoto" if field == "photo" else "sendDocument"
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{settings.BOT_TOKEN}/{method}",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except Exception as e:
        log.error("Telegram fayl yuborish xatosi (%s): %s", method, e)
        return {"ok": False, "error": str(e)}


def tg_line(o):
    if o.tg_username:
        return f"✈️ Telegram: @{html.escape(o.tg_username)} (ID {o.tg_user_id})"
    if o.tg_user_id:
        name = html.escape(o.tg_name or "profil")
        return f'✈️ Telegram: <a href="tg://user?id={o.tg_user_id}">{name}</a> (ID {o.tg_user_id})'
    return "✈️ Telegram: ulanmagan (sayt buyurtmasi)"


def order_text(o, admin_view=False):
    shop_line = f"🏪 Ustaxona: <b>{html.escape(o.shop.name)}</b>\n" if o.shop_id else ""
    est = f"{money(o.est_min)} – {money(o.est_max)}" if o.est_max else "diagnostikadan keyin"
    way = "🚚 Kuryer kerak" if o.delivery else "🏪 O'zi olib keladi"
    if o.address:
        way += f"\n📍 Manzil: {html.escape(o.address)}"
    if o.map_url:
        way += f'\n🗺 <a href="{o.map_url}">Xaritada ochish</a>'
    if o.photo_id or o.photo:
        way += "\n📷 Qurilma rasmi biriktirilgan"
    notes = f"\n📝 Tavsif: {html.escape(o.notes)}" if o.notes else ""
    pub = f"\n💬 Usta izohi: {html.escape(o.public_note)}" if o.public_note else ""
    final = ""
    if o.final_price:
        pay = "✅ To'langan" if o.paid else "⏳ To'lanmagan"
        final = f"\n💰 Yakuniy narx: {money(o.final_price)} · {pay}"
    elif o.paid:
        final = "\n💰 To'lov: ✅ To'langan"
    admin_extra = ""
    if admin_view:
        if o.parts_cost or o.final_price:
            admin_extra += f"\n🔩 Qism xarajati: {money(o.parts_cost or 0)} · 📈 Foyda: {money(o.profit)}"
        if o.internal_note:
            admin_extra += f"\n🔒 Ichki izoh: {html.escape(o.internal_note)}"
    war = f"\n🛡 Kafolat: {o.warranty_until:%d.%m.%Y} gacha" if o.warranty_until else ""
    return (
        f"<b>Buyurtma {o.code}</b>\n{shop_line}Holat: {o.get_status_display()}\n"
        f"📱 {html.escape(o.device)} {html.escape(o.model)}\nMuammo: {html.escape(o.problem)}{notes}\n"
        f"👤 {html.escape(o.name)}\n📞 {html.escape(o.phone)}\n{tg_line(o)}\n{way}\n"
        f"Taxminiy narx: {est}{final}{admin_extra}{pub}{war}"
    )


def admin_keyboard(o):
    """Buyurtma holatiga mos dinamik tugmalar."""
    oid = o.id if hasattr(o, "id") else int(o)
    st = getattr(o, "status", "new")
    rows = []

    if st == "new":
        rows.append([
            {"text": "✅ Qabul qilish", "callback_data": f"st:{oid}:accepted"},
            {"text": "❌ Bekor qilish", "callback_data": f"st:{oid}:cancelled"},
        ])
    elif st == "accepted":
        rows.append([
            {"text": "🔍 Diagnostika", "callback_data": f"st:{oid}:diag"},
            {"text": "🔧 Ta'mirlanmoqda", "callback_data": f"st:{oid}:repair"},
        ])
    elif st == "diag":
        rows.append([
            {"text": "💬 Tasdiqqa yuborish", "callback_data": f"st:{oid}:wait_approve"},
            {"text": "🔧 Ta'mirlanmoqda", "callback_data": f"st:{oid}:repair"},
        ])
    elif st == "wait_approve":
        rows.append([
            {"text": "🔧 Ta'mirlanmoqda", "callback_data": f"st:{oid}:repair"},
            {"text": "❌ Bekor qilish", "callback_data": f"st:{oid}:cancelled"},
        ])
    elif st == "repair":
        rows.append([
            {"text": "📦 Tayyor", "callback_data": f"st:{oid}:ready"},
            {"text": "🚚 Yetkazilmoqda", "callback_data": f"st:{oid}:delivering"},
        ])
    elif st in ("ready", "delivering"):
        next_row = []
        if st == "ready":
            next_row.append({"text": "🚚 Yetkazilmoqda", "callback_data": f"st:{oid}:delivering"})
        next_row.append({"text": "🏁 Topshirildi", "callback_data": f"st:{oid}:done"})
        rows.append(next_row)

    rows.append([
        {"text": "💵 Narx qo'yish", "callback_data": f"askprice:{oid}"},
        {"text": "🔩 Qism xarajati", "callback_data": f"askparts:{oid}"},
    ])
    rows.append([
        {"text": "💬 Mijozga xabar", "callback_data": f"askmsg:{oid}"},
        {"text": "📷 Tayyor rasm", "callback_data": f"askphoto:{oid}"},
    ])

    pay_row = []
    if hasattr(o, "paid") and not o.paid and st != "cancelled":
        pay_row.append({"text": "💵 To'landi", "callback_data": f"markpaid:{oid}"})
    if settings.PAYMENT_TOKEN and hasattr(o, "final_price") and o.final_price and not o.paid and o.tg_user_id:
        pay_row.append({"text": "💳 To'lov so'rash", "callback_data": f"payreq:{oid}"})
    if pay_row:
        rows.append(pay_row)
    return {"inline_keyboard": rows}


def shop_admin_ids(shop):
    return shop.admin_id_list if shop else list(settings.ADMIN_IDS)


def notify_shop_text(shop, text, **extra):
    ids = shop_admin_ids(shop)
    if not ids:
        log.warning("Ustaxona admin IDlari bo'sh")
        return
    for a in ids:
        api("sendMessage", chat_id=a, parse_mode="HTML", text=text, **extra)


def notify_admins_new(o):
    ids = shop_admin_ids(o.shop if o.shop_id else None)
    if not ids:
        return
    text = f"🔔 Yangi buyurtma ({o.get_source_display()})\n\n{order_text(o, admin_view=True)}"
    kb = admin_keyboard(o)
    for a in ids:
        api("sendMessage", chat_id=a, parse_mode="HTML", text=text, reply_markup=kb)
        if o.photo_id:
            api("sendPhoto", chat_id=a, photo=o.photo_id, caption=f"📷 {o.code}")
        elif o.photo:
            api_send_file(a, "photo", o.photo.path, caption=f"📷 {o.code}")
        if o.latitude is not None and o.longitude is not None:
            api("sendLocation", chat_id=a, latitude=o.latitude, longitude=o.longitude)


def download_file(file_id):
    """Telegramdagi faylni yuklab oladi."""
    r = api("getFile", file_id=file_id)
    path = r["result"].get("file_path") if r and r.get("ok") else None
    if not path:
        return None
    try:
        url = f"https://api.telegram.org/file/bot{settings.BOT_TOKEN}/{path}"
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.read()
    except Exception as e:
        log.error("Faylni yuklab bo'lmadi: %s", e)
        return None


def notify_status(o, status_changed=True, price_changed=False):
    if not o.tg_user_id or not settings.BOT_TOKEN:
        return
    if o.status == "wait_approve" and o.final_price:
        note = f"\n💬 Izoh: {html.escape(o.public_note)}" if o.public_note else ""
        kb = {
            "inline_keyboard": [[
                {"text": "✅ Roziman, ta'mirlang", "callback_data": f"approve:{o.id}:1"},
                {"text": "❌ Bekor qilish", "callback_data": f"approve:{o.id}:0"},
            ]]
        }
        api(
            "sendMessage",
            chat_id=o.tg_user_id,
            parse_mode="HTML",
            text=(
                f"🔍 <b>Diagnostika yakunlandi ({o.code})</b>\n"
                f"Taklif qilingan narx: <b>{money(o.final_price)}</b>{note}\n\n"
                "Ta'mirlashni tasdiqlaysizmi?"
            ),
            reply_markup=kb,
        )
        return

    if status_changed:
        msg = f"📦 Buyurtma <b>{o.code}</b> holati: {o.get_status_display()}"
        if o.public_note:
            msg += f"\n💬 Usta izohi: {html.escape(o.public_note)}"
        if o.status == "done" and o.warranty_until:
            msg += f"\n🛡 Kafolat: {o.warranty_until:%d.%m.%Y} gacha"
        api("sendMessage", chat_id=o.tg_user_id, parse_mode="HTML", text=msg)
        if o.status == "done" and not o.rating:
            kb = {"inline_keyboard": [[{"text": "⭐" * n, "callback_data": f"rate:{o.id}:{n}"}] for n in range(1, 6)]}
            api("sendMessage", chat_id=o.tg_user_id, text="Xizmatni baholang 🙏", reply_markup=kb)

    if price_changed and o.final_price and not o.paid:
        kb = None
        if settings.PAYMENT_TOKEN:
            kb = {"inline_keyboard": [[{"text": f"💳 To'lash ({money(o.final_price)})", "callback_data": f"pay:{o.id}"}]]}
        api(
            "sendMessage",
            chat_id=o.tg_user_id,
            parse_mode="HTML",
            text=f"💰 <b>{o.code}</b> buyurtmasi uchun yakuniy narx: <b>{money(o.final_price)}</b>",
            reply_markup=kb,
        )


def notify_status_async(o, status_changed=True, price_changed=False):
    if not o.tg_user_id or not settings.BOT_TOKEN:
        return
    t = threading.Thread(
        target=notify_status,
        args=(o, status_changed, price_changed),
        daemon=True,
    )
    t.start()


def notify_owners_billing(payment):
    """Platforma egasiga (Superadmin) yangi obuna to'lovi chekini yuboradi."""
    if not settings.OWNER_IDS or not settings.BOT_TOKEN:
        return
    text = (
        f"💳 <b>Yangi obuna to'lovi (#{payment.id})</b>\n\n"
        f"🏪 Ustaxona: <b>{html.escape(payment.shop.name)}</b> (/{payment.shop.slug})\n"
        f"👤 Egasi: {html.escape(payment.shop.owner.username)} · {html.escape(payment.shop.phone)}\n"
        f"💰 Summa: <b>{money(payment.amount)}</b> ({payment.months} oy)\n"
        f"📝 Izoh: {html.escape(payment.comment or '—')}"
    )
    kb = {
        "inline_keyboard": [[
            {"text": f"✅ Tasdiqlash (+{payment.months * 30} kun)", "callback_data": f"bill_ok:{payment.id}"},
            {"text": "❌ Rad etish", "callback_data": f"bill_no:{payment.id}"},
        ]]
    }
    for oid in settings.OWNER_IDS:
        if payment.receipt:
            res = api_send_file(oid, "photo", payment.receipt.path, caption=text, parse_mode="HTML", reply_markup=kb)
            if res.get("ok"):
                continue
        api("sendMessage", chat_id=oid, parse_mode="HTML", text=text, reply_markup=kb)


def run_subscription_checks():
    """Muddati yaqinlashgan yoki tugagan obunalarni tekshiradi va ogohlantiradi."""
    from django.utils import timezone
    from .models import Shop

    now = timezone.now()
    checked = 0
    warned = 0
    expired = 0
    for s in Shop.objects.exclude(sub_status="blocked"):
        checked += 1
        if s.expires_at <= now:
            if s.sub_status in ("trial", "active"):
                s.sub_status = "expired"
                s.save(update_fields=["sub_status"])
                expired += 1
                notify_shop_text(
                    s,
                    f"⛔ <b>Obuna muddati tugadi!</b>\n"
                    f"Ustaxona: <b>{html.escape(s.name)}</b>\n"
                    f"Oylik to'lov: {money(s.effective_fee)}\n"
                    "Sayt va botda yangi buyurtmalar vaqtincha to'xtatildi. "
                    "Ishni davom ettirish uchun kabinetdagi «Obuna va to'lov» bo'limidan to'lov qiling.",
                )
                for oid in settings.OWNER_IDS:
                    api(
                        "sendMessage",
                        chat_id=oid,
                        parse_mode="HTML",
                        text=f"⛔ Obuna tugadi: <b>{html.escape(s.name)}</b> (tel: {html.escape(s.phone)})",
                    )
        else:
            days = s.days_left
            if days in (5, 3, 1) and s.last_warned_days != days:
                s.last_warned_days = days
                s.save(update_fields=["last_warned_days"])
                warned += 1
                notify_shop_text(
                    s,
                    f"⚠️ <b>Obuna eslatmasi</b>\n"
                    f"<b>{html.escape(s.name)}</b> obunasi tugashiga <b>{days} kun</b> qoldi.\n"
                    f"Oylik to'lov: {money(s.effective_fee)}\n"
                    "Uzilish bo'lmasligi uchun o'z vaqtida to'lov qiling.",
                )
    return {"checked": checked, "warned": warned, "expired": expired}


def build_daily_report_text(shop, day=None):
    from django.db.models import Avg, Sum
    from django.utils import timezone

    today = day or timezone.localdate()
    new_cnt = shop.orders.filter(created__date=today).count()
    done_cnt = shop.orders.filter(completed_at__date=today, status="done").count()
    paid_qs = shop.orders.filter(paid=True, paid_at__date=today)
    rev = paid_qs.aggregate(s=Sum("final_price"))["s"] or 0
    parts = paid_qs.aggregate(s=Sum("parts_cost"))["s"] or 0
    active_cnt = shop.orders.exclude(status__in=["done", "cancelled"]).count()
    avg_rate = shop.orders.filter(completed_at__date=today, rating__isnull=False).aggregate(a=Avg("rating"))["a"]
    rate_txt = f"{round(avg_rate, 1)}/5 ⭐" if avg_rate else "—"
    return (
        f"📊 <b>Kunlik hisobot — {html.escape(shop.name)}</b> ({today:%d.%m.%Y})\n\n"
        f"🆕 Bugun kelgan buyurtmalar: <b>{new_cnt}</b>\n"
        f"🏁 Bugun topshirilgan: <b>{done_cnt}</b>\n"
        f"📋 Hozir faol: <b>{active_cnt}</b>\n"
        f"💰 Bugungi tushum: <b>{money(rev)}</b>\n"
        f"🔩 Ehtiyot qism xarajati: {money(parts)}\n"
        f"📈 Sof foyda: <b>{money(rev - parts)}</b>\n"
        f"⭐ Bugungi o'rtacha baho: {rate_txt}"
    )


def send_daily_reports(force=False):
    """Har kuni soat 21:00 dan keyin faol ustaxonalarga kunlik hisobot yuboradi."""
    from django.utils import timezone
    from .models import Shop

    now_local = timezone.localtime()
    if not force and now_local.hour < 21:
        return 0
    today = now_local.date()
    sent = 0
    for s in Shop.objects.filter(sub_status__in=["trial", "active"], expires_at__gt=timezone.now()):
        if not force and s.last_report_date == today:
            continue
        if not s.admin_id_list:
            continue
        notify_shop_text(s, build_daily_report_text(s, today))
        s.last_report_date = today
        s.save(update_fields=["last_report_date"])
        sent += 1
    return sent
