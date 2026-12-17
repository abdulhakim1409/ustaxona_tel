from django.urls import path

from . import views

urlpatterns = [
    # Platforma va autentifikatsiya
    path("healthz", views.healthz, name="healthz"),
    path("", views.platform_home, name="index"),
    path("register/", views.register_shop, name="register_shop"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("my-shop/", views.my_shop_redirect, name="my_shop"),
    path("guide/", views.guide_view, name="guide"),
    path("track/", views.track, name="track"),

    # Ustaxona vitrinasi va mijoz kuzatuvi
    path("s/<slug:slug>/", views.shop_detail, name="shop_detail"),
    path("s/<slug:slug>/track/", views.track, name="shop_track"),
    path("s/<slug:slug>/receipt/<int:pk>/", views.order_receipt, name="order_receipt"),

    # Ustaxona egasi kabineti
    path("s/<slug:slug>/panel/", views.panel, name="panel"),
    path("s/<slug:slug>/panel/photo/<int:pk>/", views.order_photo, name="order_photo"),
    path("s/<slug:slug>/panel/services/", views.panel_services, name="panel_services"),
    path("s/<slug:slug>/panel/stats/", views.panel_stats, name="panel_stats"),
    path("s/<slug:slug>/panel/settings/", views.panel_settings, name="panel_settings"),
    path("s/<slug:slug>/billing/", views.shop_billing, name="shop_billing"),

    # Platforma egasi (Superadmin)
    path("owner/", views.owner_dashboard, name="owner_dashboard"),

    # Payme / Click / Telegram webhooklar
    path("api/payme/", views.payme_webhook, name="payme_webhook"),
    path("api/click/", views.click_webhook, name="click_webhook"),
    path("tg-webhook/<str:secret>/", views.telegram_webhook, name="telegram_webhook"),

    # PWA va SEO
    path("manifest.webmanifest", views.manifest, name="manifest"),
    path("sw.js", views.service_worker, name="sw"),
    path("offline/", views.offline, name="offline"),
    path("robots.txt", views.robots_txt, name="robots_txt"),
]
