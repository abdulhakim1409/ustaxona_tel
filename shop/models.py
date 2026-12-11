from datetime import timedelta
import re
from urllib.parse import quote_plus

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

STATUS = [
    ("new", "🆕 Yangi"),
    ("accepted", "✅ Qabul qilindi"),
    ("diag", "🔍 Diagnostika"),
    ("wait_approve", "💬 Tasdiq kutilmoqda"),
    ("repair", "🔧 Ta'mirlanmoqda"),
    ("ready", "📦 Tayyor"),
    ("delivering", "🚚 Yetkazilmoqda"),
    ("done", "🏁 Topshirildi"),
    ("cancelled", "❌ Bekor qilindi"),
]
STATUS_LABELS = dict(STATUS)
PROGRESS = ["new", "accepted", "diag", "wait_approve", "repair", "ready", "delivering", "done"]

SUB_STATUS = [
    ("trial", "Sinov davri"),
    ("active", "Faol"),
    ("expired", "Muddati tugagan"),
    ("blocked", "Bloklangan"),
]

PAY_METHODS = [
    ("card", "Karta / O'tkazma (chek)"),
    ("payme", "Payme"),
    ("click", "Click"),
    ("cash", "Naqd"),
    ("manual", "Admin tomonidan"),
]

PAY_STATUS = [
    ("pending", "Kutilmoqda"),
    ("paid", "Tasdiqlangan"),
    ("rejected", "Rad etilgan"),
    ("cancelled", "Bekor qilingan"),
]


def parse_code(text):
    """'UST-1001' -> 1 (buyurtma ID). Noto'g'ri bo'lsa None."""
    t = (text or "").strip().upper().replace("UST-", "")
    return int(t) - 1000 if t.isdigit() and int(t) > 1000 else None


def normalize_phone(phone):
    return re.sub(r"\D", "", phone or "")


class PlatformSettings(models.Model):
    """Platforma egasi (Superadmin) sozlamalari: oylik narx, karta, Payme/Click."""

    brand_name = models.CharField("Platforma nomi", max_length=100, default="UstaHub")
    monthly_price = models.PositiveIntegerField("Standart oylik narx (so'm)", default=5_000_000)
    trial_days = models.PositiveSmallIntegerField("Sinov muddati (kun)", default=7)
    support_phone = models.CharField("Qo'llab-quvvatlash tel", max_length=30, blank=True)
    support_tg = models.CharField("Qo'llab-quvvatlash Telegram", max_length=64, blank=True)
    card_number = models.CharField("Karta raqami", max_length=40, blank=True)
    card_holder = models.CharField("Karta egasi", max_length=100, blank=True)
    bank_details = models.TextField("Qo'shimcha rekvizitlar", blank=True)
    payme_merchant_id = models.CharField("Payme Merchant ID", max_length=120, blank=True)
    payme_secret_key = models.CharField("Payme Secret Key", max_length=160, blank=True)
    click_service_id = models.CharField("Click Service ID", max_length=80, blank=True)
    click_merchant_id = models.CharField("Click Merchant ID", max_length=80, blank=True)
    click_secret_key = models.CharField("Click Secret Key", max_length=160, blank=True)

    class Meta:
        verbose_name = "Platforma sozlamalari"
        verbose_name_plural = "Platforma sozlamalari"

    def __str__(self):
        return f"{self.brand_name} ({self.monthly_price:,} so'm/oy)".replace(",", " ")

    @classmethod
    def get_solo(cls):
        obj = cls.objects.first()
        if not obj:
            obj = cls.objects.create(
                monthly_price=settings.DEFAULT_MONTHLY_FEE,
                trial_days=settings.TRIAL_DAYS,
                card_number=settings.OWNER_CARD,
                card_holder=settings.OWNER_CARD_HOLDER,
                payme_merchant_id=settings.PAYME_MERCHANT_ID,
                payme_secret_key=settings.PAYME_SECRET_KEY,
                click_service_id=settings.CLICK_SERVICE_ID,
                click_merchant_id=settings.CLICK_MERCHANT_ID,
                click_secret_key=settings.CLICK_SECRET_KEY,
            )
        return obj


class Shop(models.Model):
    """Platformadagi alohida ustaxona (tenant)."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="shops", verbose_name="Egasi"
    )
    name = models.CharField("Ustaxona nomi", max_length=100)
    slug = models.SlugField("Manzil kodi (slug)", max_length=80, unique=True)
    tagline = models.CharField(
        "Qisqa tavsif", max_length=160, default="Telefon, kompyuter va kalonka ta'mirlash"
    )
    phone = models.CharField("Telefon", max_length=30)
    address = models.CharField("Manzil", max_length=200, blank=True)
    work_hours = models.CharField("Ish vaqti", max_length=80, default="Har kuni 09:00–20:00")
    map_url = models.URLField("Xarita havolasi", blank=True)
    latitude = models.FloatField("Kenglik", null=True, blank=True)
    longitude = models.FloatField("Uzunlik", null=True, blank=True)
    delivery_fee = models.PositiveIntegerField("Kuryer narxi (so'm)", default=25000)
    tg_admin_ids = models.CharField(
        "Admin Telegram ID'lari", max_length=250, blank=True, help_text="Vergul bilan ajrating: 123456,789012"
    )
    warranty_default_days = models.PositiveSmallIntegerField("Standart kafolat (kun)", default=90)
    customer_card = models.CharField("Mijozlar to'lovi uchun karta (ixtiyoriy)", max_length=40, blank=True)

    # Obuna va oylik to'lov
    sub_status = models.CharField("Obuna holati", max_length=16, choices=SUB_STATUS, default="trial")
    monthly_fee = models.PositiveIntegerField(
        "Oylik narx (so'm)", null=True, blank=True, help_text="Bo'sh bo'lsa platforma standart narxi olinadi"
    )
    expires_at = models.DateTimeField("Obuna tugash vaqti")
    last_warned_days = models.IntegerField("Oxirgi ogohlantirish (kun)", null=True, blank=True)
    last_report_date = models.DateField("Oxirgi kunlik hisobot", null=True, blank=True)
    created = models.DateTimeField("Qo'shilgan", auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        verbose_name = "Ustaxona"
        verbose_name_plural = "Ustaxonalar"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name) or "ustaxona"
            slug = base
            n = 1
            while Shop.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                n += 1
                slug = f"{base}-{n}"
            self.slug = slug
        if not self.expires_at:
            days = PlatformSettings.get_solo().trial_days
            self.expires_at = timezone.now() + timedelta(days=days)
        super().save(*args, **kwargs)

    @property
    def effective_map_url(self):
        if self.map_url:
            return self.map_url
        if self.latitude is not None and self.longitude is not None:
            return f"https://www.google.com/maps?q={self.latitude},{self.longitude}"
        if self.address:
            return f"https://www.google.com/maps/search/?api=1&query={quote_plus(self.address)}"
        return ""

    @property
    def effective_fee(self):
        return self.monthly_fee if self.monthly_fee else PlatformSettings.get_solo().monthly_price

    @property
    def is_active(self):
        if self.sub_status in ("expired", "blocked"):
            return False
        return bool(self.expires_at and self.expires_at > timezone.now())

    @property
    def days_left(self):
        if not self.expires_at:
            return 0
        delta = self.expires_at - timezone.now()
        if delta.total_seconds() <= 0:
            return 0
        return max(1, (delta.seconds > 0) + delta.days) if delta.days == 0 else delta.days

    @property
    def admin_id_list(self):
        ids = [int(x.strip()) for x in (self.tg_admin_ids or "").split(",") if x.strip().isdigit()]
        return ids or list(settings.ADMIN_IDS)

    def extend_days(self, days, status="active"):
        now = timezone.now()
        base = self.expires_at if self.expires_at and self.expires_at > now else now
        self.expires_at = base + timedelta(days=int(days))
        self.sub_status = status
        self.last_warned_days = None
        self.save(update_fields=["expires_at", "sub_status", "last_warned_days"])


class BillingPayment(models.Model):
    """Ustaxonaning platformaga to'lagan oylik obuna to'lovlari."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="billing_payments", verbose_name="Ustaxona")
    amount = models.PositiveIntegerField("Summa (so'm)")
    months = models.PositiveSmallIntegerField("Oylar soni", default=1)
    method = models.CharField("Usul", max_length=16, choices=PAY_METHODS, default="card")
    status = models.CharField("Holat", max_length=16, choices=PAY_STATUS, default="pending")
    receipt = models.ImageField("To'lov cheki", upload_to="receipts/", blank=True, null=True)
    comment = models.CharField("Izoh", max_length=250, blank=True)
    external_id = models.CharField("Tashqi tranzaksiya ID", max_length=120, blank=True)
    reviewed_by = models.CharField("Tasdiqlagan", max_length=80, blank=True)
    created = models.DateTimeField("Yaratilgan", auto_now_add=True)
    paid_at = models.DateTimeField("Tasdiqlangan vaqt", null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        verbose_name = "Obuna to'lovi"
        verbose_name_plural = "Obuna to'lovlari"

    def __str__(self):
        return f"{self.shop.name} · {self.amount:,} so'm ({self.get_status_display()})".replace(",", " ")

    def approve(self, reviewer="platform"):
        if self.status == "paid":
            return False
        self.status = "paid"
        self.paid_at = timezone.now()
        self.reviewed_by = str(reviewer)[:80]
        self.save(update_fields=["status", "paid_at", "reviewed_by"])
        self.shop.extend_days(30 * self.months, status="active")
        return True


class GatewayTransaction(models.Model):
    """Payme / Click tranzaksiya holatini saqlash (idempotentlik uchun)."""

    provider = models.CharField(max_length=16)  # payme / click
    trans_id = models.CharField(max_length=120, unique=True)
    payment = models.ForeignKey(BillingPayment, on_delete=models.CASCADE, related_name="gateway_txs")
    amount_tiyin = models.BigIntegerField(default=0)
    state = models.SmallIntegerField(default=1)  # Payme: 1=created, 2=performed, -1/-2=cancelled
    create_time = models.BigIntegerField(default=0)
    perform_time = models.BigIntegerField(default=0)
    cancel_time = models.BigIntegerField(default=0)
    reason = models.SmallIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = "To'lov shlyuzi tranzaksiyasi"
        verbose_name_plural = "To'lov shlyuzi tranzaksiyalari"


class Category(models.Model):
    shop = models.ForeignKey(
        Shop, on_delete=models.CASCADE, related_name="categories", verbose_name="Ustaxona", null=True, blank=True
    )
    name = models.CharField("Qurilma turi", max_length=60)
    icon = models.CharField("Belgi (emoji)", max_length=4, default="🔧")
    order = models.PositiveSmallIntegerField("Tartib", default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "Qurilma turi"
        verbose_name_plural = "Qurilma turlari"

    def __str__(self):
        return f"{self.icon} {self.name}"


class Service(models.Model):
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name="services", verbose_name="Qurilma turi"
    )
    name = models.CharField("Xizmat / muammo", max_length=100)
    price_min = models.PositiveIntegerField("Narx (dan)", default=0, help_text="0 = diagnostikadan keyin")
    price_max = models.PositiveIntegerField("Narx (gacha)", default=0)
    days = models.CharField("Muddat", max_length=40, default="1–2 kun")

    class Meta:
        ordering = ["category__order", "id"]
        verbose_name = "Xizmat"
        verbose_name_plural = "Xizmatlar"

    def __str__(self):
        return f"{self.category.name}: {self.name}"


class Order(models.Model):
    SOURCES = [("site", "Sayt"), ("bot", "Telegram bot"), ("miniapp", "Mini App")]

    shop = models.ForeignKey(
        Shop, on_delete=models.CASCADE, related_name="orders", verbose_name="Ustaxona", null=True, blank=True
    )
    device = models.CharField("Qurilma", max_length=60)
    problem = models.CharField("Muammo", max_length=100)
    model = models.CharField("Model", max_length=80, blank=True)
    notes = models.TextField("Mijoz izohi", blank=True)
    name = models.CharField("Mijoz ismi", max_length=80)
    phone = models.CharField("Telefon", max_length=30)
    delivery = models.BooleanField("Kuryer kerak", default=False)
    address = models.CharField("Manzil", max_length=200, blank=True)
    est_min = models.PositiveIntegerField("Taxminiy narx (dan)", default=0)
    est_max = models.PositiveIntegerField("Taxminiy narx (gacha)", default=0)
    status = models.CharField("Holat", max_length=16, choices=STATUS, default="new")
    final_price = models.PositiveIntegerField("Yakuniy narx", null=True, blank=True)
    parts_cost = models.PositiveIntegerField("Ehtiyot qism xarajati", default=0)
    public_note = models.CharField("Usta izohi (mijozga)", max_length=300, blank=True)
    internal_note = models.CharField("Ichki izoh (faqat usta)", max_length=300, blank=True)
    warranty_days = models.PositiveSmallIntegerField("Kafolat (kun)", default=0)
    warranty_until = models.DateField("Kafolat muddati", null=True, blank=True)
    customer_approved = models.BooleanField("Mijoz narxni tasdiqladi", null=True, blank=True)
    rating = models.PositiveSmallIntegerField("Baho", null=True, blank=True)
    review_text = models.CharField("Mijoz sharhi", max_length=400, blank=True)
    tg_user_id = models.BigIntegerField("Telegram ID", null=True, blank=True)
    tg_username = models.CharField("Telegram username", max_length=64, blank=True)
    tg_name = models.CharField("Telegram ismi", max_length=120, blank=True)
    source = models.CharField("Manba", max_length=8, choices=SOURCES, default="site")
    photo = models.ImageField("Rasm (sayt)", upload_to="orders/", blank=True, null=True)
    photo_id = models.CharField("Rasm (Telegram file_id)", max_length=200, blank=True)
    latitude = models.FloatField("Kenglik", null=True, blank=True)
    longitude = models.FloatField("Uzunlik", null=True, blank=True)
    paid = models.BooleanField("To'langan", default=False)
    paid_at = models.DateTimeField("To'langan vaqti", null=True, blank=True)
    pay_charge_id = models.CharField("To'lov ID (Telegram)", max_length=120, blank=True)
    created = models.DateTimeField("Yaratilgan", auto_now_add=True)
    completed_at = models.DateTimeField("Topshirilgan vaqt", null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        verbose_name = "Buyurtma"
        verbose_name_plural = "Buyurtmalar"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._orig_status = self.status
        self._orig_price = self.final_price

    @property
    def code(self):
        return f"UST-{1000 + (self.pk or 0)}"

    @property
    def profit(self):
        if not self.final_price:
            return 0
        return self.final_price - (self.parts_cost or 0)

    @property
    def map_url(self):
        if self.latitude is None or self.longitude is None:
            return ""
        return f"https://www.google.com/maps?q={self.latitude},{self.longitude}"

    def __str__(self):
        return f"{self.code} · {self.device}"

    def save(self, *args, **kwargs):
        skip_notify = kwargs.pop("skip_notify", False) or getattr(self, "_skip_notify", False)
        update_fields = kwargs.get("update_fields")
        is_update = bool(self.pk)
        status_changed = (
            is_update and self._orig_status != self.status
            and (update_fields is None or "status" in update_fields)
        )
        price_changed = (
            is_update and self._orig_price != self.final_price and bool(self.final_price)
            and (update_fields is None or "final_price" in update_fields)
        )

        if self.status == "done":
            if not self.completed_at:
                self.completed_at = timezone.now()
            wd = self.warranty_days or (self.shop.warranty_default_days if self.shop_id else 90)
            if wd and not self.warranty_until:
                self.warranty_days = wd
                self.warranty_until = timezone.localdate() + timedelta(days=wd)

        super().save(*args, **kwargs)
        self._orig_status = self.status
        self._orig_price = self.final_price

        if not skip_notify and (status_changed or price_changed):
            from .telegram import notify_status_async
            notify_status_async(self, status_changed=status_changed, price_changed=price_changed)


class BotState(models.Model):
    """Aiogram FSM holatlarini bazada saqlash (bot qayta yoqilganda o'chib ketmasligi uchun)."""

    key = models.CharField(max_length=160, primary_key=True)
    state = models.CharField(max_length=160, blank=True, null=True)
    data = models.TextField(default="{}")
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Bot FSM holati"
        verbose_name_plural = "Bot FSM holatlari"


class BotProfile(models.Model):
    """Telegram foydalanuvchining oxirgi tanlagan ustaxonasi va saqlangan kontaktlari."""

    tg_user_id = models.BigIntegerField(primary_key=True)
    last_shop = models.ForeignKey(Shop, on_delete=models.SET_NULL, null=True, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.CharField(max_length=200, blank=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Bot foydalanuvchisi"
        verbose_name_plural = "Bot foydalanuvchilari"


DEFAULT_SEED_DATA = [
    ("Telefon", "📱", [
        ("Ekran almashtirish", 250000, 600000, "1–2 kun"),
        ("Batareya almashtirish", 100000, 220000, "1 kun"),
        ("Zaryad porti", 80000, 160000, "1 kun"),
        ("Suv tekkan", 150000, 400000, "2–4 kun"),
        ("Dastur / yangilash", 50000, 120000, "1 kun"),
        ("Boshqa muammo", 0, 0, "diagnostikadan keyin"),
    ]),
    ("Kompyuter / noutbuk", "💻", [
        ("Windows o'rnatish", 80000, 150000, "1 kun"),
        ("Tozalash va termopasta", 100000, 200000, "1 kun"),
        ("Ekran / klaviatura", 250000, 700000, "2–5 kun"),
        ("SSD / RAM yangilash", 100000, 250000, "1–2 kun"),
        ("Virus tozalash", 70000, 140000, "1 kun"),
        ("Boshqa muammo", 0, 0, "diagnostikadan keyin"),
    ]),
    ("Kalonka / audio", "🔊", [
        ("Ovoz chiqmaydi", 70000, 180000, "1–3 kun"),
        ("Bluetooth ulanmaydi", 60000, 140000, "1–2 kun"),
        ("Dinamik almashtirish", 100000, 250000, "2–4 kun"),
        ("Quvvat olmaydi", 60000, 150000, "1–3 kun"),
        ("Boshqa muammo", 0, 0, "diagnostikadan keyin"),
    ]),
    ("Boshqa qurilma", "🎧", [("Boshqa muammo", 0, 0, "diagnostikadan keyin")]),
]


def seed_shop_services(shop):
    if shop.categories.exists():
        return
    for i, (name, icon, items) in enumerate(DEFAULT_SEED_DATA):
        c = Category.objects.create(shop=shop, name=name, icon=icon, order=i)
        for n, a, b, d in items:
            Service.objects.create(category=c, name=n, price_min=a, price_max=b, days=d)
