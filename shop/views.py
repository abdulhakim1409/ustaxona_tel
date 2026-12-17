import hashlib
import hmac
import json
import re
import time
from datetime import timedelta
from urllib.parse import parse_qsl

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Avg, Count, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import (
    CategoryForm,
    OrderForm,
    PlatformSettingsForm,
    ReceiptUploadForm,
    ServiceForm,
    ShopRegisterForm,
    ShopSettingsForm,
)
from .models import (
    PROGRESS,
    STATUS,
    STATUS_LABELS,
    BillingPayment,
    Category,
    GatewayTransaction,
    Order,
    PlatformSettings,
    Service,
    Shop,
    normalize_phone,
    parse_code,
    seed_shop_services,
)
from .payutil import (
    build_click_url,
    build_payme_url,
    click_signature,
    to_tiyin,
    verify_payme_auth,
)
from .telegram import (
    api,
    download_file,
    money,
    notify_admins_new,
    notify_owners_billing,
    notify_shop_text,
    webhook_secret,
)

User = get_user_model()


def _verify_tg_webapp(init_data):
    """Telegram Mini App initData imzosini tekshiradi. Yaroqli bo'lsa (uid, username, full_name) qaytaradi."""
    if not init_data or not settings.BOT_TOKEN:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", settings.BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None
        user_obj = json.loads(pairs.get("user", "{}"))
        uid = int(user_obj["id"])
        full_name = f"{user_obj.get('first_name', '')} {user_obj.get('last_name', '')}".strip()
        return uid, user_obj.get("username", ""), full_name
    except Exception:
        return None


def _get_managed_shop(request, slug):
    shop = get_object_or_404(Shop, slug=slug)
    if not request.user.is_authenticated:
        raise PermissionDenied
    if not (request.user.is_superuser or shop.owner_id == request.user.id):
        raise PermissionDenied
    return shop


def _base_ctx(request, shop=None):
    ps = PlatformSettings.get_solo()
    user_shop = None
    if request.user.is_authenticated:
        user_shop = Shop.objects.filter(owner=request.user).first()
    return {
        "ps": ps,
        "shop": shop,
        "user_shop": user_shop,
        "bot": settings.BOT_USERNAME,
    }


def healthz(request):
    """UptimeRobot va Render uchun tezkor healthcheck (bazasiz)."""
    return HttpResponse("ok", content_type="text/plain")


# ---------------------------------------------------------------- Platforma va Auth
def platform_home(request):
    """Platforma bosh sahifasi: ustaxonalar katalogi va SaaS taqdimoti."""
    if request.method == "HEAD":
        return HttpResponse(status=200)
    q = request.GET.get("q", "").strip()
    shops = Shop.objects.filter(sub_status__in=["trial", "active"], expires_at__gt=timezone.now())
    if q:
        shops = shops.filter(Q(name__icontains=q) | Q(address__icontains=q))
    ctx = _base_ctx(request)
    ctx.update({"shops": shops[:24], "q": q})
    return render(request, "shop/home.html", ctx)


def guide_view(request):
    """Boshlovchilar uchun tugmali qadamma-qadam qo'llanma sahifasi."""
    return render(request, "shop/guide.html", _base_ctx(request))


def register_shop(request):
    """Yangi ustaxona ochish (sinov muddati bilan)."""
    if request.user.is_authenticated and Shop.objects.filter(owner=request.user).exists():
        return redirect("my_shop")
    form = ShopRegisterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        user = User.objects.create_user(username=d["username"], password=d["password"])
        ps = PlatformSettings.get_solo()
        shop = Shop.objects.create(
            owner=user,
            name=d["shop_name"],
            phone=d["phone"],
            address=d["address"],
            tg_admin_ids=d["tg_admin_id"].strip(),
            sub_status="trial",
            expires_at=timezone.now() + timedelta(days=ps.trial_days),
        )
        seed_shop_services(shop)
        login(request, user)
        for oid in settings.OWNER_IDS:
            api(
                "sendMessage",
                chat_id=oid,
                parse_mode="HTML",
                text=(
                    f"🆕 <b>Yangi ustaxona ro'yxatdan o'tdi!</b>\n"
                    f"🏪 {shop.name} (/s/{shop.slug}/)\n"
                    f"📞 {shop.phone}\n"
                    f"⏳ Sinov: {ps.trial_days} kun"
                ),
            )
        messages.success(request, f"Tabriklaymiz! {ps.trial_days} kunlik bepul sinov davri faollashtirildi.")
        return redirect("panel", slug=shop.slug)
    ctx = _base_ctx(request)
    ctx["form"] = form
    return render(request, "shop/register.html", ctx)


def login_view(request):
    if request.user.is_authenticated:
        return redirect("my_shop")
    err = ""
    if request.method == "POST":
        u = request.POST.get("username", "").strip()
        p = request.POST.get("password", "")
        user = authenticate(request, username=u, password=p)
        if user:
            login(request, user)
            nxt = request.GET.get("next")
            return redirect(nxt or "my_shop")
        err = "Login yoki parol noto'g'ri"
    ctx = _base_ctx(request)
    ctx["err"] = err
    return render(request, "shop/login.html", ctx)


def logout_view(request):
    logout(request)
    return redirect("index")


@login_required
def my_shop_redirect(request):
    shop = Shop.objects.filter(owner=request.user).first()
    if shop:
        return redirect("panel", slug=shop.slug)
    if request.user.is_superuser:
        return redirect("owner_dashboard")
    return redirect("register_shop")


# ---------------------------------------------------------------- Ustaxona vitrinasi (Mijoz)
def shop_detail(request, slug):
    shop = get_object_or_404(Shop, slug=slug)
    ctx = _base_ctx(request, shop=shop)
    if not shop.is_active:
        return render(request, "shop/shop_paused.html", ctx, status=200)

    form = OrderForm(request.POST or None, request.FILES or None, shop=shop)
    cooldown_err = ""
    if request.method == "POST":
        cooldown = getattr(settings, "ORDER_COOLDOWN_SECONDS", 15)
        last_ts = request.session.get("last_order_ts", 0)
        if cooldown and (time.time() - last_ts < cooldown):
            cooldown_err = "Iltimos, yangi buyurtma yuborishdan oldin bir necha soniya kuting."
        elif form.is_valid():
            d = form.cleaned_data
            s = d["service"]
            fee = shop.delivery_fee if d["delivery"] else 0
            tg_info = _verify_tg_webapp(request.POST.get("tg_init_data", ""))
            o = Order.objects.create(
                shop=shop,
                device=s.category.name,
                problem=s.name,
                model=d["model"],
                notes=d["notes"],
                name=d["name"],
                phone=d["phone"],
                delivery=d["delivery"],
                address=d["address"],
                latitude=d.get("latitude"),
                longitude=d.get("longitude"),
                photo=d.get("photo"),
                est_min=s.price_min + fee if s.price_max else 0,
                est_max=s.price_max + fee if s.price_max else 0,
                tg_user_id=tg_info[0] if tg_info else None,
                tg_username=tg_info[1] if tg_info else "",
                tg_name=tg_info[2] if tg_info else "",
                source="miniapp" if tg_info else "site",
            )
            request.session["last_order_ts"] = time.time()
            notify_admins_new(o)
            q = urlencode({"code": o.code, "phone": o.phone, "new": 1})
            return redirect(f"{reverse('shop_track', kwargs={'slug': shop.slug})}?{q}")

    reviews = shop.orders.filter(status="done", rating__isnull=False).order_by("-id")[:6]
    avg_rating = shop.orders.filter(rating__isnull=False).aggregate(a=Avg("rating"))["a"]
    ctx.update({
        "categories": shop.categories.prefetch_related("services"),
        "form": form,
        "fee": shop.delivery_fee,
        "cooldown_err": cooldown_err,
        "reviews": reviews,
        "avg_rating": round(avg_rating, 1) if avg_rating else None,
    })
    return render(request, "shop/index.html", ctx)


def track(request, slug=None):
    shop = get_object_or_404(Shop, slug=slug) if slug else None
    code = (request.GET.get("code") or request.POST.get("code") or "").strip()
    phone = (request.GET.get("phone") or request.POST.get("phone") or "").strip()
    order = None
    pk = parse_code(code)
    digits = normalize_phone(phone)[-9:]
    if pk and len(digits) >= 9:
        qs = Order.objects.select_related("shop").filter(pk=pk)
        if shop:
            qs = qs.filter(shop=shop)
        o = qs.first()
        if o and normalize_phone(o.phone).endswith(digits):
            order = o

    if request.method == "POST" and order:
        act = request.POST.get("action")
        if act == "approve" and order.status == "wait_approve":
            ok = request.POST.get("val") == "1"
            order.customer_approved = ok
            order.status = "repair" if ok else "cancelled"
            order.save()
            msg = f"✅ Mijoz {order.code} narxni tasdiqladi!" if ok else f"❌ Mijoz {order.code} ta'mirlashni bekor qildi."
            notify_shop_text(order.shop, msg)
            messages.success(request, "Javobingiz ustaxonaga yuborildi.")
        elif act == "review" and order.status == "done":
            r_raw = request.POST.get("rating", "")
            if r_raw.isdigit() and 1 <= int(r_raw) <= 5:
                order.rating = int(r_raw)
                order.review_text = request.POST.get("review_text", "").strip()[:400]
                order.save(update_fields=["rating", "review_text"], skip_notify=True)
                notify_shop_text(
                    order.shop,
                    f"⭐ Yangi baho ({order.code}): {order.rating}/5\n{order.review_text or ''}",
                )
                messages.success(request, "Rahmat! Bahoingiz saqlandi.")
        q = urlencode({"code": order.code, "phone": phone})
        target = reverse("shop_track", kwargs={"slug": shop.slug}) if shop else reverse("track")
        return redirect(f"{target}?{q}")

    steps = []
    if order and order.status != "cancelled":
        if order.status in PROGRESS:
            idx = PROGRESS.index(order.status)
        else:
            idx = 0
        steps = [
            {"label": STATUS_LABELS[k], "done": i <= idx}
            for i, k in enumerate(PROGRESS)
            if (k != "delivering" or order.delivery)
            and (k != "wait_approve" or order.status == "wait_approve" or order.customer_approved is not None)
        ]

    ctx = _base_ctx(request, shop=shop or (order.shop if order else None))
    ctx.update({
        "order": order,
        "steps": steps,
        "code": code,
        "phone": phone,
        "searched": bool(code or phone),
        "is_new": request.GET.get("new"),
    })
    return render(request, "shop/track.html", ctx)


def order_receipt(request, slug, pk):
    shop = get_object_or_404(Shop, slug=slug)
    order = get_object_or_404(Order, pk=pk, shop=shop)
    is_owner = request.user.is_authenticated and (request.user.is_superuser or shop.owner_id == request.user.id)
    digits = normalize_phone(request.GET.get("phone", ""))[-9:]
    phone_ok = len(digits) >= 9 and normalize_phone(order.phone).endswith(digits)
    if not (is_owner or phone_ok):
        raise PermissionDenied("Kvitansiyani ko'rish uchun buyurtma telefon raqami kerak")
    ctx = _base_ctx(request, shop=shop)
    ctx["order"] = order
    return render(request, "shop/receipt.html", ctx)


# ---------------------------------------------------------------- Ustaxona Egasi Kabineti
@login_required
def panel(request, slug):
    shop = _get_managed_shop(request, slug)
    if not shop.is_active and not request.user.is_superuser:
        messages.error(request, "Obuna muddati tugagan. Paneldan foydalanish uchun oylik to'lovni amalga oshiring.")
        return redirect("shop_billing", slug=shop.slug)

    if request.method == "POST":
        o = get_object_or_404(Order, pk=request.POST.get("id"), shop=shop)
        st = request.POST.get("quick") or request.POST.get("status_sel")
        if st in STATUS_LABELS:
            o.status = st
        fp = request.POST.get("final_price", "").strip().replace(" ", "")
        if fp.isdigit():
            o.final_price = int(fp)
        pc = request.POST.get("parts_cost", "").strip().replace(" ", "")
        if pc.isdigit():
            o.parts_cost = int(pc)
        wd = request.POST.get("warranty_days", "").strip()
        if wd.isdigit():
            o.warranty_days = int(wd)
        if "public_note" in request.POST:
            o.public_note = request.POST.get("public_note", "").strip()[:300]
        if "internal_note" in request.POST:
            o.internal_note = request.POST.get("internal_note", "").strip()[:300]
        if request.POST.get("markpaid") and not o.paid:
            o.paid = True
            o.paid_at = timezone.now()
        o.save()
        messages.success(request, f"{o.code} saqlandi.")
        return redirect(request.get_full_path())

    f = request.GET.get("s", "new")
    q = request.GET.get("q", "").strip()
    qs = shop.orders.all()
    if q:
        pk_q = parse_code(q)
        cond = Q(name__icontains=q) | Q(phone__icontains=q) | Q(model__icontains=q) | Q(problem__icontains=q)
        if pk_q:
            cond |= Q(pk=pk_q)
        qs = qs.filter(cond)
    elif f == "new":
        qs = qs.filter(status="new")
    elif f == "active":
        qs = qs.exclude(status__in=["done", "cancelled"])
    elif f == "wait":
        qs = qs.filter(status="wait_approve")
    elif f == "done":
        qs = qs.filter(status="done")

    ctx = _base_ctx(request, shop=shop)
    ctx.update({
        "orders": qs[:60],
        "s": f,
        "q": q,
        "statuses": STATUS,
        "n_new": shop.orders.filter(status="new").count(),
        "n_wait": shop.orders.filter(status="wait_approve").count(),
    })
    return render(request, "shop/panel.html", ctx)


@login_required
def order_photo(request, slug, pk):
    shop = _get_managed_shop(request, slug)
    o = get_object_or_404(Order, pk=pk, shop=shop)
    if o.photo:
        with open(o.photo.path, "rb") as f:
            return HttpResponse(f.read(), content_type="image/jpeg")
    if o.photo_id:
        data = download_file(o.photo_id)
        if data:
            return HttpResponse(data, content_type="image/jpeg")
    raise Http404("Rasm yo'q")


@login_required
def panel_services(request, slug):
    shop = _get_managed_shop(request, slug)
    if not shop.is_active and not request.user.is_superuser:
        return redirect("shop_billing", slug=shop.slug)

    cat_form = CategoryForm()
    svc_form = ServiceForm(shop=shop)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add_cat":
            cat_form = CategoryForm(request.POST)
            if cat_form.is_valid():
                c = cat_form.save(commit=False)
                c.shop = shop
                c.save()
                messages.success(request, "Kategoriya qo'shildi.")
                return redirect("panel_services", slug=shop.slug)
        elif action == "del_cat":
            Category.objects.filter(pk=request.POST.get("cat_id"), shop=shop).delete()
            messages.success(request, "Kategoriya o'chirildi.")
            return redirect("panel_services", slug=shop.slug)
        elif action == "add_svc":
            svc_form = ServiceForm(request.POST, shop=shop)
            if svc_form.is_valid():
                svc_form.save()
                messages.success(request, "Xizmat qo'shildi.")
                return redirect("panel_services", slug=shop.slug)
        elif action == "edit_svc":
            sv = get_object_or_404(Service, pk=request.POST.get("svc_id"), category__shop=shop)
            sv.name = request.POST.get("name", sv.name).strip()[:100]
            pmin = request.POST.get("price_min", "").strip()
            pmax = request.POST.get("price_max", "").strip()
            if pmin.isdigit():
                sv.price_min = int(pmin)
            if pmax.isdigit():
                sv.price_max = int(pmax)
            sv.days = request.POST.get("days", sv.days).strip()[:40]
            sv.save()
            messages.success(request, "Xizmat yangilandi.")
            return redirect("panel_services", slug=shop.slug)
        elif action == "del_svc":
            Service.objects.filter(pk=request.POST.get("svc_id"), category__shop=shop).delete()
            messages.success(request, "Xizmat o'chirildi.")
            return redirect("panel_services", slug=shop.slug)

    ctx = _base_ctx(request, shop=shop)
    ctx.update({
        "categories": shop.categories.prefetch_related("services"),
        "cat_form": cat_form,
        "svc_form": svc_form,
    })
    return render(request, "shop/panel_services.html", ctx)


@login_required
def panel_stats(request, slug):
    shop = _get_managed_shop(request, slug)
    if not shop.is_active and not request.user.is_superuser:
        return redirect("shop_billing", slug=shop.slug)

    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    orders = shop.orders.all()
    done_paid = orders.filter(paid=True)
    month_paid = done_paid.filter(created__gte=month_start)

    total_rev = done_paid.aggregate(s=Sum("final_price"))["s"] or 0
    total_parts = done_paid.aggregate(s=Sum("parts_cost"))["s"] or 0
    month_rev = month_paid.aggregate(s=Sum("final_price"))["s"] or 0
    month_parts = month_paid.aggregate(s=Sum("parts_cost"))["s"] or 0
    avg_rate = orders.filter(rating__isnull=False).aggregate(a=Avg("rating"))["a"]
    top_problems = (
        orders.values("device", "problem")
        .annotate(cnt=Count("id"))
        .order_by("-cnt")[:8]
    )

    ctx = _base_ctx(request, shop=shop)
    ctx.update({
        "total_orders": orders.count(),
        "active_orders": orders.exclude(status__in=["done", "cancelled"]).count(),
        "done_orders": orders.filter(status="done").count(),
        "total_rev": total_rev,
        "total_parts": total_parts,
        "total_profit": total_rev - total_parts,
        "month_rev": month_rev,
        "month_profit": month_rev - month_parts,
        "avg_rating": round(avg_rate, 1) if avg_rate else "—",
        "top_problems": top_problems,
    })
    return render(request, "shop/panel_stats.html", ctx)


@login_required
def panel_settings(request, slug):
    shop = _get_managed_shop(request, slug)
    if not shop.is_active and not request.user.is_superuser:
        return redirect("shop_billing", slug=shop.slug)

    form = ShopSettingsForm(request.POST or None, instance=shop)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Ustaxona sozlamalari saqlandi.")
        return redirect("panel_settings", slug=shop.slug)
    ctx = _base_ctx(request, shop=shop)
    ctx["form"] = form
    return render(request, "shop/panel_settings.html", ctx)


@login_required
def shop_billing(request, slug):
    """Ustaxona egasining oylik obuna va to'lov sahifasi (bloklanganda ham ochiq)."""
    shop = _get_managed_shop(request, slug)
    ps = PlatformSettings.get_solo()
    receipt_form = ReceiptUploadForm(request.POST or None, request.FILES or None)

    if request.method == "POST":
        pay_action = request.POST.get("pay_action")
        if pay_action in ("payme", "click"):
            months = int(request.POST.get("months") or 1)
            months = max(1, min(12, months))
            amount = shop.effective_fee * months
            bp = BillingPayment.objects.create(
                shop=shop,
                amount=amount,
                months=months,
                method=pay_action,
                status="pending",
                comment=f"{months} oylik obuna ({pay_action.upper()})",
            )
            ret_url = request.build_absolute_uri(reverse("shop_billing", kwargs={"slug": shop.slug}))
            if pay_action == "payme" and ps.payme_merchant_id:
                return redirect(build_payme_url(ps.payme_merchant_id, bp.id, amount, ret_url))
            if pay_action == "click" and ps.click_service_id and ps.click_merchant_id:
                return redirect(build_click_url(ps.click_service_id, ps.click_merchant_id, bp.id, amount, ret_url))
            bp.delete()
            messages.error(request, "Bu to'lov tizimi hali platforma egasi tomonidan sozlanmagan.")
            return redirect("shop_billing", slug=shop.slug)

        if receipt_form.is_valid():
            bp = receipt_form.save(commit=False)
            bp.shop = shop
            bp.amount = shop.effective_fee * bp.months
            bp.method = "card"
            bp.status = "pending"
            bp.save()
            notify_owners_billing(bp)
            messages.success(request, "Chek yuborildi! Platforma egasi tasdiqlashi bilan obuna faollashadi.")
            return redirect("shop_billing", slug=shop.slug)

    ctx = _base_ctx(request, shop=shop)
    ctx.update({
        "form": receipt_form,
        "payments": shop.billing_payments.all()[:20],
        "has_payme": bool(ps.payme_merchant_id),
        "has_click": bool(ps.click_service_id and ps.click_merchant_id),
    })
    return render(request, "shop/billing.html", ctx)


# ---------------------------------------------------------------- Platforma Egasi (Superadmin)
@login_required
def owner_dashboard(request):
    """Faqat platforma egasi (is_superuser) uchun barcha ustaxonalar va to'lovlar boshqaruvi."""
    if not request.user.is_superuser:
        raise PermissionDenied("Faqat platforma egasi kira oladi")

    ps = PlatformSettings.get_solo()
    ps_form = PlatformSettingsForm(instance=ps)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save_platform":
            ps_form = PlatformSettingsForm(request.POST, instance=ps)
            if ps_form.is_valid():
                ps_form.save()
                messages.success(request, "Platforma sozlamalari saqlandi.")
                return redirect("owner_dashboard")
        elif action == "approve_payment":
            bp = get_object_or_404(BillingPayment, pk=request.POST.get("payment_id"))
            if bp.approve(reviewer=request.user.username):
                notify_shop_text(
                    bp.shop,
                    f"✅ <b>Obuna to'lovingiz tasdiqlandi!</b>\n"
                    f"Summa: {money(bp.amount)} ({bp.months} oy)\n"
                    f"Yangi muddat: {bp.shop.expires_at:%d.%m.%Y} gacha",
                )
                messages.success(request, f"{bp.shop.name} to'lovi tasdiqlandi (+{bp.months * 30} kun).")
            return redirect("owner_dashboard")
        elif action == "reject_payment":
            bp = get_object_or_404(BillingPayment, pk=request.POST.get("payment_id"))
            if bp.status == "pending":
                bp.status = "rejected"
                bp.reviewed_by = request.user.username
                bp.save(update_fields=["status", "reviewed_by"])
                notify_shop_text(bp.shop, "❌ Yuborilgan obuna to'lov cheki rad etildi. Iltimos, administrator bilan bog'laning.")
                messages.warning(request, "To'lov rad etildi.")
            return redirect("owner_dashboard")
        elif action == "shop_extend":
            s = get_object_or_404(Shop, pk=request.POST.get("shop_id"))
            days = int(request.POST.get("days") or 30)
            s.extend_days(days, status="active")
            BillingPayment.objects.create(
                shop=s,
                amount=s.effective_fee if days >= 28 else 0,
                months=max(1, days // 30),
                method="manual",
                status="paid",
                comment=f"Admin uzaytirish (+{days} kun)",
                reviewed_by=request.user.username,
                paid_at=timezone.now(),
            )
            notify_shop_text(s, f"✅ Ustaxona obunasi {days} kunga uzaytirildi ({s.expires_at:%d.%m.%Y} gacha).")
            messages.success(request, f"{s.name} +{days} kunga uzaytirildi.")
            return redirect("owner_dashboard")
        elif action == "shop_block":
            s = get_object_or_404(Shop, pk=request.POST.get("shop_id"))
            s.sub_status = "blocked"
            s.save(update_fields=["sub_status"])
            messages.warning(request, f"{s.name} bloklandi.")
            return redirect("owner_dashboard")
        elif action == "shop_fee":
            s = get_object_or_404(Shop, pk=request.POST.get("shop_id"))
            fee_raw = request.POST.get("monthly_fee", "").strip().replace(" ", "")
            s.monthly_fee = int(fee_raw) if fee_raw.isdigit() else None
            s.save(update_fields=["monthly_fee"])
            messages.success(request, f"{s.name} oylik narxi yangilandi.")
            return redirect("owner_dashboard")

    shops = Shop.objects.annotate(order_count=Count("orders")).order_by("-id")
    pending = BillingPayment.objects.select_related("shop").filter(status="pending")
    recent_paid = BillingPayment.objects.select_related("shop").filter(status="paid")[:15]
    total_billing_rev = BillingPayment.objects.filter(status="paid").aggregate(s=Sum("amount"))["s"] or 0

    ctx = _base_ctx(request)
    ctx.update({
        "ps_form": ps_form,
        "shops": shops,
        "pending_payments": pending,
        "recent_paid": recent_paid,
        "total_billing_rev": total_billing_rev,
        "active_shops_count": sum(1 for s in shops if s.is_active),
    })
    return render(request, "shop/owner.html", ctx)


# ---------------------------------------------------------------- Payme / Click Webhooklar
def _payme_err(req_id, code, msg):
    return JsonResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": {"uz": msg, "ru": msg, "en": msg}}})


@csrf_exempt
@require_POST
def payme_webhook(request):
    ps = PlatformSettings.get_solo()
    try:
        body = json.loads(request.body.decode("utf-8"))
    except Exception:
        return _payme_err(None, -32700, "Parse error")

    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    if not verify_payme_auth(request.headers.get("Authorization", ""), ps.payme_secret_key):
        return _payme_err(req_id, -32504, "Ruxsat yo'q")

    if method == "CheckPerformTransaction":
        bid = (params.get("account") or {}).get("billing_id")
        bp = BillingPayment.objects.filter(pk=bid).first() if str(bid).isdigit() else None
        if not bp:
            return _payme_err(req_id, -31050, "To'lov topilmadi")
        if bp.status != "pending":
            return _payme_err(req_id, -31051, "To'lov allaqachon yakunlangan")
        if int(params.get("amount", 0)) != to_tiyin(bp.amount):
            return _payme_err(req_id, -31001, "Summa noto'g'ri")
        return JsonResponse({"jsonrpc": "2.0", "id": req_id, "result": {"allow": True}})

    if method == "CreateTransaction":
        tid = params.get("id")
        tx = GatewayTransaction.objects.filter(provider="payme", trans_id=tid).first()
        if tx:
            if tx.state != 1:
                return _payme_err(req_id, -31008, "Tranzaksiya holati noto'g'ri")
            return JsonResponse({"jsonrpc": "2.0", "id": req_id, "result": {
                "create_time": tx.create_time, "transaction": str(tx.id), "state": tx.state,
            }})
        bid = (params.get("account") or {}).get("billing_id")
        bp = BillingPayment.objects.filter(pk=bid, status="pending").first() if str(bid).isdigit() else None
        if not bp:
            return _payme_err(req_id, -31050, "To'lov topilmadi")
        if int(params.get("amount", 0)) != to_tiyin(bp.amount):
            return _payme_err(req_id, -31001, "Summa noto'g'ri")
        now_ms = int(time.time() * 1000)
        tx = GatewayTransaction.objects.create(
            provider="payme", trans_id=tid, payment=bp,
            amount_tiyin=to_tiyin(bp.amount), state=1, create_time=now_ms,
        )
        return JsonResponse({"jsonrpc": "2.0", "id": req_id, "result": {
            "create_time": tx.create_time, "transaction": str(tx.id), "state": tx.state,
        }})

    if method == "PerformTransaction":
        tx = GatewayTransaction.objects.select_related("payment__shop").filter(
            provider="payme", trans_id=params.get("id")
        ).first()
        if not tx:
            return _payme_err(req_id, -31003, "Tranzaksiya topilmadi")
        if tx.state == 1:
            tx.state = 2
            tx.perform_time = int(time.time() * 1000)
            tx.save(update_fields=["state", "perform_time"])
            tx.payment.external_id = tx.trans_id
            tx.payment.save(update_fields=["external_id"])
            if tx.payment.approve("Payme"):
                notify_shop_text(tx.payment.shop, f"✅ Payme orqali obuna to'lovi qabul qilindi (+{tx.payment.months * 30} kun)!")
                for oid in settings.OWNER_IDS:
                    api("sendMessage", chat_id=oid, text=f"💰 Payme to'lov: {tx.payment.shop.name} · {money(tx.payment.amount)}")
        return JsonResponse({"jsonrpc": "2.0", "id": req_id, "result": {
            "transaction": str(tx.id), "perform_time": tx.perform_time, "state": tx.state,
        }})

    if method == "CancelTransaction":
        tx = GatewayTransaction.objects.select_related("payment").filter(
            provider="payme", trans_id=params.get("id")
        ).first()
        if not tx:
            return _payme_err(req_id, -31003, "Tranzaksiya topilmadi")
        if tx.state > 0:
            tx.state = -1 if tx.state == 1 else -2
            tx.cancel_time = int(time.time() * 1000)
            tx.reason = params.get("reason")
            tx.save(update_fields=["state", "cancel_time", "reason"])
            tx.payment.status = "cancelled"
            tx.payment.save(update_fields=["status"])
        return JsonResponse({"jsonrpc": "2.0", "id": req_id, "result": {
            "transaction": str(tx.id), "cancel_time": tx.cancel_time, "state": tx.state,
        }})

    if method == "CheckTransaction":
        tx = GatewayTransaction.objects.filter(provider="payme", trans_id=params.get("id")).first()
        if not tx:
            return _payme_err(req_id, -31003, "Tranzaksiya topilmadi")
        return JsonResponse({"jsonrpc": "2.0", "id": req_id, "result": {
            "create_time": tx.create_time, "perform_time": tx.perform_time,
            "cancel_time": tx.cancel_time, "transaction": str(tx.id),
            "state": tx.state, "reason": tx.reason,
        }})

    return _payme_err(req_id, -32601, "Metod topilmadi")


@csrf_exempt
@require_POST
def click_webhook(request):
    ps = PlatformSettings.get_solo()
    d = request.POST
    click_trans_id = d.get("click_trans_id", "")
    service_id = d.get("service_id", "")
    merchant_trans_id = d.get("merchant_trans_id", "")
    merchant_prepare_id = d.get("merchant_prepare_id", "")
    amount = d.get("amount", "")
    action = d.get("action", "")
    error_code = d.get("error", "0")
    sign_time = d.get("sign_time", "")
    sign_string = d.get("sign_string", "")

    expected = click_signature(
        click_trans_id, service_id, ps.click_secret_key,
        merchant_trans_id, amount, action, sign_time, merchant_prepare_id,
    )
    if not ps.click_secret_key or not hmac.compare_digest(expected, sign_string):
        return JsonResponse({"error": -1, "error_note": "SIGN CHECK FAILED"})

    bp = BillingPayment.objects.select_related("shop").filter(pk=merchant_trans_id).first() if str(merchant_trans_id).isdigit() else None
    if not bp:
        return JsonResponse({"error": -5, "error_note": "Order not found"})

    try:
        amt_int = int(float(amount))
    except Exception:
        amt_int = -1
    if amt_int != bp.amount:
        return JsonResponse({"error": -2, "error_note": "Incorrect amount"})

    if action == "0":
        if bp.status != "pending":
            return JsonResponse({"error": -4, "error_note": "Already paid"})
        return JsonResponse({
            "click_trans_id": click_trans_id,
            "merchant_trans_id": merchant_trans_id,
            "merchant_prepare_id": bp.id,
            "error": 0,
            "error_note": "Success",
        })

    if action == "1":
        if str(error_code) != "0" and int(error_code) < 0:
            bp.status = "cancelled"
            bp.save(update_fields=["status"])
            return JsonResponse({"error": -9, "error_note": "Transaction cancelled"})
        if bp.status == "pending":
            bp.external_id = str(click_trans_id)
            bp.save(update_fields=["external_id"])
            if bp.approve("Click"):
                notify_shop_text(bp.shop, f"✅ Click orqali obuna to'lovi qabul qilindi (+{bp.months * 30} kun)!")
                for oid in settings.OWNER_IDS:
                    api("sendMessage", chat_id=oid, text=f"💰 Click to'lov: {bp.shop.name} · {money(bp.amount)}")
        return JsonResponse({
            "click_trans_id": click_trans_id,
            "merchant_trans_id": merchant_trans_id,
            "merchant_confirm_id": bp.id,
            "error": 0,
            "error_note": "Success",
        })

    return JsonResponse({"error": -3, "error_note": "Action not found"})


@csrf_exempt
@require_POST
def telegram_webhook(request, secret):
    """Bepul hostinglarda (masalan PythonAnywhere) botni polling o'rniga webhook bilan ishlatish."""
    expected = webhook_secret()
    if not settings.BOT_TOKEN or not hmac.compare_digest(secret, expected):
        return HttpResponse(status=403)
    header_sec = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if header_sec and not hmac.compare_digest(header_sec, expected):
        return HttpResponse(status=403)
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"ok": False}, status=400)
    from .management.commands.runbot import process_webhook_update
    process_webhook_update(data)
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------- PWA & SEO
def manifest(request):
    ps = PlatformSettings.get_solo()
    icon = lambda n, sz, purpose="any": {
        "src": static(f"shop/icons/{n}"), "sizes": sz, "type": "image/png", "purpose": purpose
    }
    data = {
        "name": ps.brand_name,
        "short_name": ps.brand_name[:16],
        "description": "Ustaxonalar platformasi: telefon, kompyuter va texnika ta'mirlash",
        "start_url": "/?source=pwa",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "lang": "uz",
        "background_color": "#f6f8fb",
        "theme_color": "#1f6feb",
        "icons": [
            icon("icon-192.png", "192x192"),
            icon("icon-512.png", "512x512"),
            icon("icon-maskable-512.png", "512x512", "maskable"),
        ],
        "shortcuts": [
            {"name": "Ustaxonalar", "url": "/"},
            {"name": "Buyurtmani kuzatish", "url": "/track/"},
        ],
    }
    return JsonResponse(data, content_type="application/manifest+json")


def service_worker(request):
    r = render(request, "shop/sw.js", content_type="application/javascript")
    r["Service-Worker-Allowed"] = "/"
    r["Cache-Control"] = "no-cache"
    return r


def offline(request):
    return render(request, "shop/offline.html", _base_ctx(request))


def robots_txt(request):
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /owner/",
        "Disallow: /api/",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain")
