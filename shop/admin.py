from django.contrib import admin
from django.utils.html import format_html

from .models import BillingPayment, BotProfile, Category, GatewayTransaction, Order, PlatformSettings, Service, Shop


@admin.register(PlatformSettings)
class PlatformSettingsAdmin(admin.ModelAdmin):
    list_display = ("brand_name", "monthly_price", "trial_days", "card_number")


@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "owner", "phone", "sub_status", "expires_at", "is_active")
    list_filter = ("sub_status",)
    search_fields = ("name", "slug", "phone", "owner__username")


@admin.register(BillingPayment)
class BillingPaymentAdmin(admin.ModelAdmin):
    list_display = ("shop", "amount", "months", "method", "status", "created", "paid_at")
    list_filter = ("status", "method")
    search_fields = ("shop__name", "external_id")


@admin.register(GatewayTransaction)
class GatewayTransactionAdmin(admin.ModelAdmin):
    list_display = ("provider", "trans_id", "payment", "state")


admin.site.site_header = "Telefon ustaxonasi — Platforma"
admin.site.site_title = "UstaHub Admin"
admin.site.index_title = "Platforma boshqaruv paneli"


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "shop", "icon", "order")
    list_editable = ("icon", "order")
    list_filter = ("shop",)


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "price_min", "price_max", "days")
    list_editable = ("price_min", "price_max", "days")
    list_filter = ("category__shop", "category")


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        "code", "shop", "name", "phone", "device", "model", "problem",
        "delivery", "status", "final_price", "paid", "map_link", "source", "created",
    )
    list_editable = ("status", "final_price", "paid")
    list_filter = ("shop", "status", "paid", "source", "delivery", "device")
    search_fields = ("name", "phone", "address", "model", "tg_username", "id")
    readonly_fields = (
        "created", "completed_at", "tg_user_id", "tg_username", "tg_name",
        "rating", "review_text", "photo_id", "latitude", "longitude", "paid_at", "pay_charge_id",
    )

    @admin.display(description="Lokatsiya")
    def map_link(self, o):
        if o.map_url:
            return format_html('<a href="{}" target="_blank">🗺 Xarita</a>', o.map_url)
        return "—"


@admin.register(BotProfile)
class BotProfileAdmin(admin.ModelAdmin):
    list_display = ("tg_user_id", "last_shop", "phone", "updated")
