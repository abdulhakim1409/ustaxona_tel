import re

from django import forms
from django.contrib.auth import get_user_model
from django.utils.text import slugify

from .models import BillingPayment, Category, PlatformSettings, Service, Shop

User = get_user_model()


class OrderForm(forms.Form):
    service = forms.ModelChoiceField(queryset=Service.objects.none())
    model = forms.CharField(max_length=80, required=False)
    notes = forms.CharField(max_length=600, required=False)
    name = forms.CharField(max_length=80)
    phone = forms.CharField(max_length=30)
    delivery = forms.BooleanField(required=False)
    address = forms.CharField(max_length=200, required=False)
    latitude = forms.FloatField(required=False)
    longitude = forms.FloatField(required=False)
    photo = forms.ImageField(required=False)

    def __init__(self, *args, shop=None, **kwargs):
        super().__init__(*args, **kwargs)
        if shop is not None:
            self.fields["service"].queryset = Service.objects.select_related("category").filter(category__shop=shop)
        else:
            self.fields["service"].queryset = Service.objects.select_related("category")

    def clean_phone(self):
        p = self.cleaned_data["phone"].strip()
        if len(re.sub(r"\D", "", p)) < 9:
            raise forms.ValidationError("Telefon raqam noto'g'ri (kamida 9 ta raqam bo'lishi kerak)")
        return p

    def clean_photo(self):
        f = self.cleaned_data.get("photo")
        if f and f.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Rasm hajmi 5 MB dan oshmasligi kerak")
        return f

    def clean(self):
        d = super().clean()
        if d.get("delivery") and not d.get("address"):
            self.add_error("address", "Kuryer uchun manzil yozing")
        return d


class ShopRegisterForm(forms.Form):
    username = forms.CharField(max_length=60, label="Login")
    password = forms.CharField(min_length=6, widget=forms.PasswordInput, label="Parol")
    shop_name = forms.CharField(max_length=100, label="Ustaxona nomi")
    phone = forms.CharField(max_length=30, label="Telefon raqami")
    address = forms.CharField(max_length=200, required=False, label="Manzil")
    tg_admin_id = forms.CharField(max_length=50, required=False, label="Telegram ID (ixtiyoriy)")

    def clean_username(self):
        u = self.cleaned_data["username"].strip().lower()
        if not re.match(r"^[a-z0-9_.-]+$", u):
            raise forms.ValidationError("Login faqat lotin harflari, raqam va _.- belgilaridan iborat bo'lsin")
        if User.objects.filter(username=u).exists():
            raise forms.ValidationError("Bu login band, boshqa login tanlang")
        return u

    def clean_shop_name(self):
        name = self.cleaned_data["shop_name"].strip()
        if len(name) < 3:
            raise forms.ValidationError("Ustaxona nomi juda qisqa")
        if not slugify(name):
            raise forms.ValidationError("Ustaxona nomida lotin harflari yoki raqamlar bo'lsin")
        return name

    def clean_phone(self):
        p = self.cleaned_data["phone"].strip()
        if len(re.sub(r"\D", "", p)) < 9:
            raise forms.ValidationError("Telefon raqam noto'g'ri")
        return p


class ShopSettingsForm(forms.ModelForm):
    class Meta:
        model = Shop
        fields = [
            "name", "tagline", "phone", "address", "work_hours",
            "map_url", "latitude", "longitude",
            "delivery_fee", "tg_admin_ids", "warranty_default_days", "customer_card",
        ]


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "icon", "order"]


class ServiceForm(forms.ModelForm):
    class Meta:
        model = Service
        fields = ["category", "name", "price_min", "price_max", "days"]

    def __init__(self, *args, shop=None, **kwargs):
        super().__init__(*args, **kwargs)
        if shop is not None:
            self.fields["category"].queryset = Category.objects.filter(shop=shop)


class ReceiptUploadForm(forms.ModelForm):
    class Meta:
        model = BillingPayment
        fields = ["months", "receipt", "comment"]

    def clean_months(self):
        m = self.cleaned_data.get("months") or 1
        if m < 1 or m > 12:
            raise forms.ValidationError("Oylar soni 1 dan 12 gacha bo'lishi kerak")
        return m

    def clean_receipt(self):
        f = self.cleaned_data.get("receipt")
        if not f:
            raise forms.ValidationError("To'lov cheki rasmini yuklang")
        if f.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Chek rasmi 5 MB dan oshmasligi kerak")
        return f


class PlatformSettingsForm(forms.ModelForm):
    class Meta:
        model = PlatformSettings
        fields = [
            "brand_name", "monthly_price", "trial_days", "support_phone", "support_tg",
            "card_number", "card_holder", "bank_details",
            "payme_merchant_id", "payme_secret_key",
            "click_service_id", "click_merchant_id", "click_secret_key",
        ]
