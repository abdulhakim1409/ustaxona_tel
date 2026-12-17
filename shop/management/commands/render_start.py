"""Render uchun migratsiya, Telegram webhook sozlash va web serverni ishga tushirish."""
import asyncio
import os
import sys

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Render web service ni tayyorlaydi va Gunicorn ni ishga tushiradi"

    def handle(self, *args, **options):
        call_command("migrate", interactive=False, verbosity=1)

        username = os.getenv("DJANGO_SUPERUSER_USERNAME", "").strip()
        password = os.getenv("DJANGO_SUPERUSER_PASSWORD", "")
        if username and password:
            User = get_user_model()
            if not User.objects.filter(username=username).exists():
                User.objects.create_superuser(
                    username=username,
                    email=os.getenv("DJANGO_SUPERUSER_EMAIL", ""),
                    password=password,
                )
                self.stdout.write(self.style.SUCCESS("Boshlang'ich admin yaratildi."))

        from shop.models import PlatformSettings, Shop

        PlatformSettings.get_solo()
        if not Shop.objects.exists():
            call_command("seed")
            shop = Shop.objects.first()
            if shop and settings.OWNER_IDS and not shop.tg_admin_ids.strip():
                shop.tg_admin_ids = ",".join(str(x) for x in settings.OWNER_IDS)
                shop.save(update_fields=["tg_admin_ids"])
            self.stdout.write(self.style.SUCCESS("Boshlang'ich ustaxona va xizmatlar yaratildi."))

        self.stdout.write(
            f"render_start status: has_bot_token={bool(settings.BOT_TOKEN)} "
            f"has_owner_ids={bool(settings.OWNER_IDS)} site_url={settings.SITE_URL!r}"
        )
        if settings.BOT_TOKEN and settings.SITE_URL.startswith("https://"):
            from shop.management.commands.runbot import build_bot_and_dp, configure_bot_ui
            from shop.telegram import webhook_secret

            async def setup_webhook():
                bot, _ = build_bot_and_dp()
                try:
                    secret = webhook_secret()
                    await bot.set_webhook(
                        url=f"{settings.SITE_URL}/tg-webhook/{secret}/",
                        secret_token=secret,
                        allowed_updates=["message", "callback_query", "pre_checkout_query"],
                        drop_pending_updates=False,
                    )
                    await configure_bot_ui(bot)
                    self.stdout.write(self.style.SUCCESS("Telegram webhook sozlandi."))
                finally:
                    await bot.session.close()

            try:
                asyncio.run(setup_webhook())
            except Exception as exc:
                self.stderr.write(f"Telegram webhook sozlashda xato (server ishga tushaveradi): {exc}")
        else:
            self.stdout.write("BOT_TOKEN yoki SITE_URL yo'q: Telegram webhook hozircha sozlanmadi.")

        sys.stdout.flush()
        sys.stderr.flush()
        port = os.getenv("PORT", "10000")
        os.execvp("gunicorn", [
            "gunicorn", "config.wsgi:application",
            "--bind", f"0.0.0.0:{port}",
            "--worker-class", "gthread",
            "--workers", "1",
            "--threads", "4",
            "--timeout", "120",
        ])
